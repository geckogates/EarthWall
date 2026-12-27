package com.geckogates.earthwall

import android.annotation.SuppressLint
import android.util.Base64
import java.io.File
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL
import java.security.MessageDigest
import java.security.cert.CertificateException
import java.security.cert.X509Certificate
import javax.net.ssl.HttpsURLConnection
import javax.net.ssl.SSLContext
import javax.net.ssl.X509TrustManager
import org.json.JSONObject

/** The computer shows a key that nobody said yes to yet (or another one than last time). */
class UnknownKey(val key: String) : IOException("Not connected yet: open EarthWall and tap Connect.") {
    /** What the Remote tab shows. */
    val code get() = key.take(24).uppercase().chunked(4).joinToString(" ")
}

/** Asking again won't help until [seconds] are over; null: until something is changed in the settings. */
class Refused(message: String, val seconds: Long?) : IOException(message)

class Answer(val fresh: Boolean, val tag: String?, val taken: String?, val again: Long)

/** EarthWall on the computer: see earthwall/remote.py there. */
class Computer(address: String, private val user: String, private val password: String, private val key: String) {
    private val base = "https://" + whole(address)

    /** Puts the picture into [file], unless it still is the one called [tag]. Blocks. */
    fun picture(what: String, tag: String?, file: File): Answer {
        val line = open("/view.jpg?$what")
        try {
            if (tag != null && file.exists()) line.setRequestProperty("If-None-Match", tag)
            val code = try {
                line.responseCode
            } catch (e: IOException) {
                val seen = seenKey
                if (seen != null && seen != key) throw UnknownKey(seen)
                throw e
            }
            val again = line.getHeaderField("X-Again")?.toLongOrNull() ?: 0
            val taken = line.getHeaderField("X-Taken")
            if (code == HttpURLConnection.HTTP_NOT_MODIFIED) return Answer(false, tag, taken, again)
            if (code != HttpURLConnection.HTTP_OK) throw refusal(line, code)
            val part = File(file.path + ".part")
            line.inputStream.use { from -> part.outputStream().use { from.copyTo(it) } }
            if (line.contentLengthLong != part.length()) throw IOException("The picture didn't arrive in one piece.")
            if (!part.renameTo(file)) throw IOException("The picture can't be saved.")
            return Answer(true, line.getHeaderField("ETag"), taken, again)
        } finally {
            line.disconnect()
        }
    }

    private fun refusal(line: HttpURLConnection, code: Int): Refused {
        val said = try {
            JSONObject(line.errorStream.bufferedReader().readText()).getString("error")
        } catch (_: Exception) {
            "The computer answered with error $code."
        }
        return when (code) {
            401 -> Refused("Wrong user name or password.", null)
            400, 404 -> Refused(said, null)
            else -> Refused(said, line.getHeaderField("Retry-After")?.toLongOrNull() ?: 300)
        }
    }

    companion object {
        /** The address as name:port. Without a port it would reach whatever else answers https on that computer. */
        fun whole(address: String): String {
            val bare = address.trim().replace(Regex("^[a-zA-Z]+://"), "").substringBefore('/')
            return if (Regex(":\\d+$").containsMatchIn(bare)) bare else bare.trimEnd(':') + ":18785"
        }
    }

    private var seenKey: String? = null

    /**
     * The computer made its certificate itself, so no authority can vouch for it, and its name says nothing. What
     * counts is its key: the one whose code the owner compared with the Remote tab, and no other.
     */
    @SuppressLint("CustomX509TrustManager")
    private inner class OnlyThatKey : X509TrustManager {
        override fun checkServerTrusted(chain: Array<X509Certificate>, how: String) {
            val seen = MessageDigest.getInstance("SHA-256").digest(chain[0].publicKey.encoded)
                .joinToString("") { "%02x".format(it) }
            seenKey = seen
            if (key.isEmpty() || seen != key) throw CertificateException("another key")
        }

        override fun checkClientTrusted(chain: Array<X509Certificate>, how: String) = throw CertificateException()
        override fun getAcceptedIssuers() = emptyArray<X509Certificate>()
    }

    private fun open(path: String): HttpsURLConnection {
        val line = URL(base + path).openConnection() as HttpsURLConnection
        line.sslSocketFactory = SSLContext.getInstance("TLS").apply { init(null, arrayOf(OnlyThatKey()), null) }.socketFactory
        line.setHostnameVerifier { _, _ -> true }   // the key was checked, see above
        line.connectTimeout = 10_000
        line.readTimeout = 60_000
        line.instanceFollowRedirects = false
        line.useCaches = false
        val login = Base64.encodeToString("$user:$password".toByteArray(), Base64.NO_WRAP)
        line.setRequestProperty("Authorization", "Basic $login")
        return line
    }
}
