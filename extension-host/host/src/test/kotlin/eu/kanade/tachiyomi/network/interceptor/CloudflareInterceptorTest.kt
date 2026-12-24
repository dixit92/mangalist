package eu.kanade.tachiyomi.network.interceptor

import okhttp3.MediaType.Companion.toMediaType
import okhttp3.Protocol
import okhttp3.Request
import okhttp3.Response
import okhttp3.ResponseBody.Companion.toResponseBody
import org.junit.jupiter.api.Assertions.assertFalse
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test

class CloudflareInterceptorTest {
    private fun makeResponse(
        code: Int,
        server: String? = "cloudflare",
        contentType: String? = "text/html; charset=utf-8",
        cfMitigated: String? = null,
        body: String = "",
    ): Response {
        val req = Request.Builder().url("https://example.invalid/api/v2/chapters").build()
        val builder = Response.Builder()
            .request(req)
            .protocol(Protocol.HTTP_1_1)
            .code(code)
            .message("Test")
            .body(body.toResponseBody(contentType?.toMediaType()))
        if (server != null) builder.header("Server", server)
        if (contentType != null) builder.header("Content-Type", contentType)
        if (cfMitigated != null) builder.header("cf-mitigated", cfMitigated)
        return builder.build()
    }

    @Test
    fun `json 403 without cf-mitigated is not treated as a Cloudflare challenge`() {
        val resp = makeResponse(
            code = 403,
            contentType = "application/json; charset=utf-8",
            body = """{"message":"Missing token.","code":"missing_token"}""",
        )
        assertFalse(CloudflareInterceptor.isCloudflareChallenge(resp))
    }

    @Test
    fun `json 403 with cf-mitigated challenge header is treated as a Cloudflare challenge`() {
        val resp = makeResponse(
            code = 403,
            contentType = "application/json",
            cfMitigated = "challenge",
        )
        assertTrue(CloudflareInterceptor.isCloudflareChallenge(resp))
    }

    @Test
    fun `html 403 and 503 from cloudflare are treated as challenges`() {
        assertTrue(CloudflareInterceptor.isCloudflareChallenge(makeResponse(code = 403, contentType = "text/html")))
        assertTrue(CloudflareInterceptor.isCloudflareChallenge(makeResponse(code = 503, contentType = null)))
    }

    @Test
    fun `non-cloudflare or 200 responses are not treated as challenges`() {
        assertFalse(CloudflareInterceptor.isCloudflareChallenge(makeResponse(code = 200, contentType = "text/html")))
        assertFalse(CloudflareInterceptor.isCloudflareChallenge(makeResponse(code = 403, server = "nginx")))
    }
}
