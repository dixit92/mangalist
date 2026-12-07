package mangalist.extensionhost

import okhttp3.OkHttpClient
import kotlin.io.path.createDirectories
import kotlin.io.path.createTempDirectory
import kotlin.io.path.exists
import kotlin.io.path.readText
import kotlin.io.path.writeText
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertTrue

/** The record of what is installed (`installed.json`). */
class ExtensionRegistryTest {
    private val root = createTempDirectory("registry").resolve("extensions")

    @Test
    fun `a record cut off mid-write is moved aside and the host starts with no extensions`() {
        val cut = """[{"pkg": "eu.kanade.tachiyomi.extension.en.good", "name": "Go"""
        root.createDirectories().resolve("installed.json").writeText(cut)
        val registry = ExtensionRegistry(root, OkHttpClient())
        registry.loadInstalled()
        assertEquals(emptyList(), registry.installed.keys.toList())
        assertEquals(emptyList(), registry.sources.keys.toList())
        assertFalse(root.resolve("installed.json").exists())
        assertEquals(cut, root.resolve("installed.json.bad").readText())
    }

    @Test
    fun `startup sweeps leftover new jars and installed json tmp without touching real files`() {
        root.createDirectories()
        val staleJar1 = root.resolve("new-eu.kanade.tachiyomi.extension.en.a-v1.0.jar").apply { writeText("partial") }
        val staleJar2 = root.resolve("new-eu.kanade.tachiyomi.extension.en.b-v2.0.jar").apply { writeText("partial") }
        val staleTmp = root.resolve("installed.json.tmp").apply { writeText("partial") }
        val realJar = root.resolve("eu.kanade.tachiyomi.extension.en.a-v1.0.jar").apply { writeText("keep") }

        val registry = ExtensionRegistry(root, OkHttpClient())
        registry.loadInstalled()

        assertFalse(staleJar1.exists())
        assertFalse(staleJar2.exists())
        assertFalse(staleTmp.exists())
        assertTrue(realJar.exists())
    }
}
