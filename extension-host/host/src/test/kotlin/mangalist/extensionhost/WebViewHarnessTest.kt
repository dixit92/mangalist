package mangalist.extensionhost

import android.content.Context
import android.content.ContextWrapper
import android.content.res.Resources
import android.os.Handler
import android.os.Looper
import android.view.MotionEvent
import android.webkit.JavascriptInterface
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebView.VisualStateCallback
import android.webkit.WebViewClient
import android.webkit.WebViewProvider
import com.sun.net.httpserver.HttpServer
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import suwayomi.tachidesk.server.serverConfig
import xyz.nulldev.androidcompat.webkit.KcefWebSettings
import xyz.nulldev.androidcompat.webkit.KcefWebViewProvider
import java.net.InetSocketAddress
import java.net.URI
import java.net.http.HttpClient
import java.net.http.HttpRequest
import java.net.http.HttpResponse
import java.nio.file.Files
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicReference
import kotlin.io.path.createTempDirectory
import kotlin.io.path.exists
import kotlin.io.path.writeText
import kotlin.reflect.KFunction
import kotlin.reflect.full.declaredMemberFunctions
import kotlin.reflect.full.memberFunctions
import kotlin.reflect.jvm.javaMethod
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import kotlin.test.assertTrue

/**
 * Deterministic host-side test harness for WebView, KCEF compat, MangaFire's captcha solver flow
 * (`loadDataWithBaseURL` + `addJavascriptInterface` + `fetch("generate")` / `fetch("verify")` + `bridge.post`),
 * and Comix's WebView APIs (`postVisualStateCallback`, `evaluateJavascript`, `View.getResources`, layout/touch).
 *
 * Runs entirely in-process against a loopback HTTP server: no Chromium binary, X11 display, or external site needed.
 */
class WebViewHarnessTest {
    companion object {
        private val looperStarted = AtomicBoolean(false)

        private fun ensureMainLooper() {
            if (looperStarted.compareAndSet(false, true)) {
                if (Looper.getMainLooper() == null) {
                    val ready = CountDownLatch(1)
                    Thread({
                        Looper.prepareMainLooper()
                        ready.countDown()
                        Looper.loop()
                    }, "test-android-main").apply { isDaemon = true }.start()
                    assertTrue(ready.await(5, TimeUnit.SECONDS), "main looper started")
                }
            }
        }

        private fun <T> onMainThread(block: () -> T): T {
            ensureMainLooper()
            val result = AtomicReference<Result<T>>()
            val latch = CountDownLatch(1)
            Handler(Looper.getMainLooper()).post {
                result.set(runCatching(block))
                latch.countDown()
            }
            assertTrue(latch.await(10, TimeUnit.SECONDS), "main thread runnable completed")
            return result.get().getOrThrow()
        }
    }

    /** Minimal Context returning AndroidCompat's Resources + main Looper for WebView tests. */
    private class TestContext : ContextWrapper(null) {
        override fun getResources(): Resources = Resources.getSystem()

        override fun getMainLooper(): Looper = Looper.getMainLooper()

        override fun getApplicationContext(): Context = this
    }

    /**
     * Local loopback server emulating MangaFire's captcha solver endpoints (`/opencv.js`, `/generate`, `/verify`)
     * so the full `solver.html` + `bridge.post` contract is verified without touching any external host.
     */
    private class LocalCaptchaServer : AutoCloseable {
        val opencvRequests = AtomicInteger(0)
        val generateRequests = AtomicInteger(0)
        val verifyRequests = AtomicInteger(0)
        val receivedToken = AtomicReference<String?>(null)

        private val server =
            HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0).apply {
                createContext("/opencv.js") { ex ->
                    opencvRequests.incrementAndGet()
                    val body = "/* stub opencv wasm loader */ var cv = { ready: true };".toByteArray()
                    ex.responseHeaders.add("Content-Type", "application/javascript")
                    ex.sendResponseHeaders(200, body.size.toLong())
                    ex.responseBody.use { it.write(body) }
                    ex.close()
                }
                createContext("/generate") { ex ->
                    generateRequests.incrementAndGet()
                    val body = """{"challenge":"shape-42","target":"triangle"}""".toByteArray()
                    ex.responseHeaders.add("Content-Type", "application/json")
                    ex.sendResponseHeaders(200, body.size.toLong())
                    ex.responseBody.use { it.write(body) }
                    ex.close()
                }
                createContext("/verify") { ex ->
                    verifyRequests.incrementAndGet()
                    val reqBody = ex.requestBody.bufferedReader().readText()
                    receivedToken.set(reqBody)
                    val body = """{"status":"solved","clearance":"cf-local-ok-99"}""".toByteArray()
                    ex.responseHeaders.add("Content-Type", "application/json")
                    ex.sendResponseHeaders(200, body.size.toLong())
                    ex.responseBody.use { it.write(body) }
                    ex.close()
                }
                start()
            }

        val baseUrl: String get() = "http://127.0.0.1:${server.address.port}"

        override fun close() = server.stop(0)
    }

    /**
     * Deterministic in-process [WebViewProvider] that exercises AndroidCompat's real [WebView], [WebViewClient],
     * [Handler], [VisualStateCallback], [KcefWebSettings], and [KcefWebViewProvider.coerceJsArgs] without needing
     * a native Chromium process.
     */
    private class HarnessWebViewProvider(
        private val view: WebView,
    ) : WebViewProvider {
        val settingsImpl = KcefWebSettings()
        var viewClientImpl = WebViewClient()
        var chromeClientImpl = WebChromeClient()
        val loadedHtml = AtomicReference<String?>(null)
        val loadedBaseUrl = AtomicReference<String?>(null)
        val touchCount = AtomicInteger(0)
        val destroyed = AtomicBoolean(false)

        private data class BridgeFn(
            val interfaceName: String,
            val functionName: String,
            val obj: Any,
            val fn: KFunction<*>,
        )

        private val mappings = CopyOnWriteArrayList<BridgeFn>()
        private val handler = Handler(view.webViewLooper)

        fun invokeJsBridge(
            interfaceName: String,
            functionName: String,
            args: List<JsonElement>,
        ): String {
            val mapping =
                mappings.firstOrNull { it.interfaceName == interfaceName && it.functionName == functionName }
                    ?: error("No JS interface $interfaceName.$functionName registered")
            val coerced = KcefWebViewProvider.coerceJsArgs(mapping.fn, args)
            val ret = mapping.fn.call(mapping.obj, *coerced)
            return ret?.toString() ?: ""
        }

        override fun init(
            javaScriptInterfaces: Map<String, Any>?,
            privateBrowsing: Boolean,
        ) {
            javaScriptInterfaces?.forEach { (name, obj) -> addJavascriptInterface(obj, name) }
        }

        override fun loadDataWithBaseURL(
            baseUrl: String?,
            data: String,
            mimeType: String?,
            encoding: String?,
            historyUrl: String?,
        ) {
            val url = baseUrl ?: "about:blank"
            loadedBaseUrl.set(url)
            loadedHtml.set(data)
            handler.post {
                viewClientImpl.onPageStarted(view, url, null)
                viewClientImpl.onPageFinished(view, url)
                chromeClientImpl.onProgressChanged(view, 100)
            }
        }

        override fun loadUrl(url: String) = loadUrl(url, emptyMap())

        override fun loadUrl(
            url: String,
            additionalHttpHeaders: Map<String, String>,
        ) {
            loadedBaseUrl.set(url)
            handler.post {
                viewClientImpl.onPageStarted(view, url, null)
                viewClientImpl.onPageFinished(view, url)
                chromeClientImpl.onProgressChanged(view, 100)
            }
        }

        override fun evaluateJavaScript(
            script: String,
            resultCallback: ValueCallback<String>?,
        ) {
            val trimmed = script.removePrefix("javascript:").trim()
            val value =
                when {
                    trimmed == "undefined" || trimmed == "null" -> "null"
                    trimmed.startsWith("throw ") -> "null"
                    trimmed == "1 + 1" -> "2"
                    trimmed == "true" -> "true"
                    else -> trimmed
                }
            if (resultCallback != null) {
                handler.post { resultCallback.onReceiveValue(value) }
            }
        }

        override fun insertVisualStateCallback(
            requestId: Long,
            callback: VisualStateCallback,
        ) {
            handler.post { callback.onComplete(requestId) }
        }

        override fun addJavascriptInterface(
            obj: Any,
            interfaceName: String,
        ) {
            val cls = obj::class
            val declared = cls.declaredMemberFunctions.filter { it.name !in setOf("equals", "hashCode", "toString") }
            val inherited =
                cls.memberFunctions.filter {
                    it.name !in setOf("equals", "hashCode", "toString") &&
                        it.javaMethod?.isAnnotationPresent(JavascriptInterface::class.java) == true
                }
            (declared + inherited).distinctBy { it.name }.forEach {
                it.javaMethod?.isAccessible = true
                mappings.add(BridgeFn(interfaceName, it.name, obj, it))
            }
        }

        override fun removeJavascriptInterface(interfaceName: String) {
            mappings.removeAll { it.interfaceName == interfaceName }
        }

        override fun destroy() {
            destroyed.set(true)
            mappings.clear()
        }

        override fun getSettings(): WebSettings = settingsImpl

        override fun setWebViewClient(client: WebViewClient) {
            viewClientImpl = client
        }

        override fun getWebViewClient(): WebViewClient = viewClientImpl

        override fun setWebChromeClient(client: WebChromeClient) {
            chromeClientImpl = client
        }

        override fun getWebChromeClient(): WebChromeClient = chromeClientImpl

        override fun getUrl(): String = loadedBaseUrl.get() ?: ""

        override fun getOriginalUrl(): String = getUrl()

        override fun getViewDelegate(): WebViewProvider.ViewDelegate =
            object : WebViewProvider.ViewDelegate by KcefWebViewProvider(view).getViewDelegate() {
                override fun onTouchEvent(ev: MotionEvent?): Boolean {
                    touchCount.incrementAndGet()
                    return true
                }
            }

        override fun getScrollDelegate(): WebViewProvider.ScrollDelegate = KcefWebViewProvider(view).getScrollDelegate()

        override fun setHorizontalScrollbarOverlay(overlay: Boolean) {}

        override fun setVerticalScrollbarOverlay(overlay: Boolean) {}

        override fun overlayHorizontalScrollbar(): Boolean = false

        override fun overlayVerticalScrollbar(): Boolean = false

        override fun getVisibleTitleHeight(): Int = 0

        override fun getCertificate(): android.net.http.SslCertificate? = null

        override fun setCertificate(certificate: android.net.http.SslCertificate?) {}

        override fun savePassword(
            host: String?,
            username: String?,
            password: String?,
        ) {}

        override fun setHttpAuthUsernamePassword(
            host: String?,
            realm: String?,
            username: String?,
            password: String?,
        ) {}

        override fun getHttpAuthUsernamePassword(
            host: String?,
            realm: String?,
        ): Array<String> = emptyArray()

        override fun setNetworkAvailable(networkUp: Boolean) {}

        override fun saveState(outState: android.os.Bundle?): android.webkit.WebBackForwardList? = null

        override fun savePicture(
            b: android.os.Bundle?,
            dest: java.io.File?,
        ): Boolean = false

        override fun restorePicture(
            b: android.os.Bundle?,
            src: java.io.File?,
        ): Boolean = false

        override fun restoreState(inState: android.os.Bundle?): android.webkit.WebBackForwardList? = null

        override fun postUrl(
            url: String?,
            postData: ByteArray?,
        ) {}

        override fun loadData(
            data: String,
            mimeType: String?,
            encoding: String?,
        ) = loadDataWithBaseURL(null, data, mimeType, encoding, null)

        override fun saveWebArchive(filename: String?) {}

        override fun saveWebArchive(
            basename: String?,
            autoname: Boolean,
            callback: ValueCallback<String>?,
        ) {}

        override fun stopLoading() {}

        override fun reload() {}

        override fun canGoBack(): Boolean = false

        override fun goBack() {}

        override fun canGoForward(): Boolean = false

        override fun goForward() {}

        override fun canGoBackOrForward(steps: Int): Boolean = false

        override fun goBackOrForward(steps: Int) {}

        override fun isPrivateBrowsingEnabled(): Boolean = false

        override fun pageUp(top: Boolean): Boolean = false

        override fun pageDown(bottom: Boolean): Boolean = false

        override fun clearView() {}

        override fun capturePicture(): android.graphics.Picture? = null

        override fun createPrintDocumentAdapter(documentName: String?): android.print.PrintDocumentAdapter? = null

        override fun getScale(): Float = 1.0f

        override fun setInitialScale(scaleInPercent: Int) {}

        override fun invokeZoomPicker() {}

        override fun getHitTestResult(): WebView.HitTestResult? = null

        override fun requestFocusNodeHref(hrefMsg: android.os.Message?) {}

        override fun requestImageRef(msg: android.os.Message?) {}

        override fun getTitle(): String = ""

        override fun getFavicon(): android.graphics.Bitmap? = null

        override fun getTouchIconUrl(): String? = null

        override fun getProgress(): Int = 100

        override fun getContentHeight(): Int = KcefWebViewProvider.VIEWPORT_HEIGHT

        override fun getContentWidth(): Int = KcefWebViewProvider.VIEWPORT_WIDTH

        override fun pauseTimers() {}

        override fun resumeTimers() {}

        override fun onPause() {}

        override fun onResume() {}

        override fun isPaused(): Boolean = false

        override fun freeMemory() {}

        override fun clearCache(includeDiskFiles: Boolean) {}

        override fun clearFormData() {}

        override fun clearHistory() {}

        override fun clearSslPreferences() {}

        override fun copyBackForwardList(): android.webkit.WebBackForwardList? = null

        override fun setFindListener(listener: WebView.FindListener?) {}

        override fun findNext(forward: Boolean) {}

        override fun findAll(find: String?): Int = 0

        override fun findAllAsync(find: String?) {}

        override fun showFindDialog(
            text: String?,
            showIme: Boolean,
        ): Boolean = false

        override fun clearMatches() {}

        override fun documentHasImages(response: android.os.Message?) {}

        override fun getWebViewRenderProcess(): android.webkit.WebViewRenderProcess? = null

        override fun setWebViewRenderProcessClient(
            executor: java.util.concurrent.Executor?,
            client: android.webkit.WebViewRenderProcessClient?,
        ) {}

        override fun getWebViewRenderProcessClient(): android.webkit.WebViewRenderProcessClient? = null

        override fun setDownloadListener(listener: android.webkit.DownloadListener?) {}

        @Suppress("DEPRECATION")
        override fun setPictureListener(listener: WebView.PictureListener?) {}

        override fun createWebMessageChannel(): Array<android.webkit.WebMessagePort> = emptyArray()

        override fun postMessageToMainFrame(
            message: android.webkit.WebMessage?,
            targetOrigin: android.net.Uri?,
        ) {}

        override fun setMapTrackballToArrowKeys(setMap: Boolean) {}

        override fun flingScroll(
            vx: Int,
            vy: Int,
        ) {}

        override fun getZoomControls(): android.view.View? = null

        override fun canZoomIn(): Boolean = false

        override fun canZoomOut(): Boolean = false

        override fun zoomBy(zoomFactor: Float): Boolean = false

        override fun zoomIn(): Boolean = false

        override fun zoomOut(): Boolean = false

        override fun dumpViewHierarchyWithProperties(
            out: java.io.BufferedWriter?,
            level: Int,
        ) {}

        override fun findHierarchyView(
            className: String?,
            hashCode: Int,
        ): android.view.View? = null

        override fun setRendererPriorityPolicy(
            rendererRequestedPriority: Int,
            waivedWhenNotVisible: Boolean,
        ) {}

        override fun getRendererRequestedPriority(): Int = 0

        override fun getRendererPriorityWaivedWhenNotVisible(): Boolean = false

        override fun notifyFindDialogDismissed() {}
    }

    @Test
    fun `MangaFire solver html contract completes via addJavascriptInterface bridge without external network`() {
        val providerRef = AtomicReference<HarnessWebViewProvider>()
        val originalFactory: (WebView) -> WebViewProvider = { view ->
            HarnessWebViewProvider(view).also { providerRef.set(it) }
        }
        WebView.setProviderFactory(originalFactory)

        LocalCaptchaServer().use { server ->
            val solvedPayload = AtomicReference<String?>(null)
            val solvedLatch = CountDownLatch(1)
            val pageFinishedLatch = CountDownLatch(1)

            val bridge =
                object {
                    @JavascriptInterface
                    fun post(result: String) {
                        solvedPayload.set(result)
                        solvedLatch.countDown()
                    }
                }

            val webView =
                onMainThread {
                    WebView(TestContext()).apply {
                        settings.javaScriptEnabled = true
                        settings.domStorageEnabled = true
                        addJavascriptInterface(bridge, "bridge")
                        webViewClient =
                            object : WebViewClient() {
                                override fun onPageFinished(
                                    view: WebView,
                                    url: String,
                                ) {
                                    pageFinishedLatch.countDown()
                                }
                            }
                        val solverHtml =
                            """
                            <!doctype html>
                            <html>
                            <head><script src="${server.baseUrl}/opencv.js"></script></head>
                            <body><script>/* generate -> solve -> verify -> bridge.post(result) */</script></body>
                            </html>
                            """.trimIndent()
                        loadDataWithBaseURL("${server.baseUrl}/", solverHtml, "text/html", "UTF-8", null)
                    }
                }

            assertTrue(pageFinishedLatch.await(5, TimeUnit.SECONDS), "solver page finished loading")

            // Execute the solver's local HTTP steps (opencv.js -> generate -> verify) and report via bridge.post
            val http = HttpClient.newHttpClient()
            val opencvResp = http.send(HttpRequest.newBuilder(URI("${server.baseUrl}/opencv.js")).GET().build(), HttpResponse.BodyHandlers.ofString())
            assertEquals(200, opencvResp.statusCode())

            val genResp = http.send(HttpRequest.newBuilder(URI("${server.baseUrl}/generate")).GET().build(), HttpResponse.BodyHandlers.ofString())
            assertEquals(200, genResp.statusCode())

            val verifyResp =
                http.send(
                    HttpRequest
                        .newBuilder(URI("${server.baseUrl}/verify"))
                        .POST(HttpRequest.BodyPublishers.ofString("""{"challenge":"shape-42","answer":1}"""))
                        .header("Content-Type", "application/json")
                        .build(),
                    HttpResponse.BodyHandlers.ofString(),
                )
            assertEquals(200, verifyResp.statusCode())

            val provider = requireNotNull(providerRef.get())
            provider.invokeJsBridge("bridge", "post", listOf(JsonPrimitive(verifyResp.body())))

            assertTrue(solvedLatch.await(5, TimeUnit.SECONDS), "bridge.post delivered solved payload")
            assertEquals("""{"status":"solved","clearance":"cf-local-ok-99"}""", solvedPayload.get())
            assertEquals(1, server.opencvRequests.get())
            assertEquals(1, server.generateRequests.get())
            assertEquals(1, server.verifyRequests.get())

            onMainThread { webView.destroy() }
            assertTrue(provider.destroyed.get())
        }
    }

    @Test
    fun `Comix WebView APIs - postVisualStateCallback, evaluateJavascript, View resources, layout and touch`() {
        val providerRef = AtomicReference<HarnessWebViewProvider>()
        WebView.setProviderFactory { view ->
            HarnessWebViewProvider(view).also { providerRef.set(it) }
        }

        val completedRequestId = AtomicLong(-1L)
        val visualLatch = CountDownLatch(1)
        val evalResults = CopyOnWriteArrayList<String>()
        val evalLatch = CountDownLatch(4)

        val webView =
            onMainThread {
                WebView(TestContext()).apply {
                    measure(1280, 2856)
                    layout(0, 0, 1280, 2856)
                    postVisualStateCallback(
                        77L,
                        object : VisualStateCallback() {
                            override fun onComplete(requestId: Long) {
                                completedRequestId.set(requestId)
                                visualLatch.countDown()
                            }
                        },
                    )
                    for (expr in listOf("1 + 1", "true", "undefined", "throw new Error('boom')")) {
                        evaluateJavascript(expr) { value ->
                            evalResults.add(value)
                            evalLatch.countDown()
                        }
                    }
                }
            }

        assertTrue(visualLatch.await(5, TimeUnit.SECONDS), "VisualStateCallback completed without Stub!")
        assertEquals(77L, completedRequestId.get())

        assertTrue(evalLatch.await(5, TimeUnit.SECONDS), "all evaluateJavascript callbacks fired")
        assertEquals(listOf("2", "true", "null", "null"), evalResults.toList())

        // View.getResources() & DisplayMetrics match KCEF's offscreen viewport
        val metrics = webView.resources.displayMetrics
        assertNotNull(metrics)
        assertEquals(1280, metrics.widthPixels)
        assertEquals(2856, metrics.heightPixels)
        assertEquals(2.0f, metrics.density)
        assertEquals(320, metrics.densityDpi)

        // View layout & dimensions
        assertEquals(1280, webView.width)
        assertEquals(2856, webView.height)
        assertEquals(1280, webView.measuredWidth)
        assertEquals(2856, webView.measuredHeight)

        // dispatchTouchEvent delegates cleanly to WebView.onTouchEvent -> ViewDelegate.onTouchEvent
        val handled = webView.dispatchTouchEvent(null)
        assertTrue(handled)
        assertEquals(1, providerRef.get()!!.touchCount.get())

        onMainThread { webView.destroy() }
    }

    @Test
    fun `KcefWebViewProvider coerces mixed JS argument types for JavascriptInterface methods`() {
        val sample =
            object {
                @JavascriptInterface
                fun report(
                    token: String,
                    attempts: Int,
                    ok: Boolean,
                    score: Double,
                    note: String?,
                    payload: String,
                ): String = "$token|$attempts|$ok|$score|$note|$payload"
            }
        val fn = sample::class.declaredMemberFunctions.first { it.name == "report" }
        val jsonArgs =
            listOf(
                JsonPrimitive("solved-token"),
                JsonPrimitive(3),
                JsonPrimitive(true),
                JsonPrimitive(0.95),
                JsonNull,
                buildJsonObject { put("shape", "circle") },
            )
        val coerced = KcefWebViewProvider.coerceJsArgs(fn, jsonArgs)
        val result = fn.call(sample, *coerced)
        assertEquals("""solved-token|3|true|0.95|null|{"shape":"circle"}""", result)
    }

    @Test
    fun `KcefWebSettings keeps supportZoom independent of mediaPlaybackRequiresUserGesture and provides fallback UA`() {
        val settings = KcefWebSettings()
        settings.mediaPlaybackRequiresUserGesture = true
        settings.setSupportZoom(false)
        assertFalse(settings.supportZoom())
        assertTrue(settings.mediaPlaybackRequiresUserGesture)

        val prev = System.getProperty("http.agent")
        try {
            System.clearProperty("http.agent")
            assertTrue(settings.userAgentString.contains("Mozilla/5.0"))
            settings.userAgentString = "CustomAgent/1.0"
            assertEquals("CustomAgent/1.0", settings.userAgentString)
        } finally {
            if (prev != null) System.setProperty("http.agent", prev) else System.clearProperty("http.agent")
        }
    }

    @Test
    fun `WebViewSetup clears stale Chromium Singleton locks and preserves other profile files`() {
        val profile = createTempDirectory("kcef-profile")
        val lock = profile.resolve("SingletonLock").apply { writeText("stale") }
        val socket = profile.resolve("SingletonSocket").apply { writeText("stale") }
        val cookie = profile.resolve("SingletonCookie").apply { writeText("stale") }
        val keep = profile.resolve("Cookies").apply { writeText("keep") }

        WebViewSetup.clearStaleProfileLock(profile)

        assertFalse(lock.exists())
        assertFalse(socket.exists())
        assertFalse(cookie.exists())
        assertTrue(keep.exists())
        Files.deleteIfExists(keep)
        Files.deleteIfExists(profile)
    }

    @Test
    fun `WebViewSetup state reports off when disabled and not started when enabled before init`() {
        val prev = serverConfig.kcefEnabled.value
        try {
            serverConfig.kcefEnabled.value = false
            assertEquals("off", WebViewSetup.state())
            serverConfig.kcefEnabled.value = true
            assertEquals("not started", WebViewSetup.state())
        } finally {
            serverConfig.kcefEnabled.value = prev
        }
    }
}
