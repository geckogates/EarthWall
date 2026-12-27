package com.geckogates.earthwall

import android.content.Context
import android.content.SharedPreferences
import android.graphics.BitmapFactory
import android.net.ConnectivityManager
import android.os.Handler
import android.os.Looper
import java.io.File
import java.io.IOException
import java.util.concurrent.Executors

/** The settings, the last picture, and when the next one is due. One for the whole app. */
class Pictures private constructor(private val app: Context) {
    val settings: SharedPreferences = app.getSharedPreferences("settings", Context.MODE_PRIVATE)
    private val about = app.getSharedPreferences("pictures", Context.MODE_PRIVATE)
    private val worker = Executors.newSingleThreadExecutor()
    private val main = Handler(Looper.getMainLooper())
    private val listeners = LinkedHashSet<() -> Unit>()

    var address by Text("address")
    var user by Text("user")
    var password by Text("password")
    var key by Text("key")
    private var shape by Text("shape", "flat")
    private var center by Text("center", "sun")
    private var shift by Text("shift", "0.0")
    private var latitude by Text("latitude")
    private var zoom by Text("zoom", "1.0")
    private var up by Text("up", "0.0")
    var minutes by Text("minutes", "15")
    var mobile by Text("mobile", "yes")

    var place: Place
        get() = Place(shape == "globe", center == "sun", center.toDoubleOrNull() ?: -95.0, shift.toDoubleOrNull() ?: 0.0,
            latitude.toDoubleOrNull(), zoom.toDoubleOrNull() ?: 1.0, up.toDoubleOrNull() ?: 0.0)
        set(value) {
            shape = if (value.globe) "globe" else "flat"
            center = if (value.followsSun) "sun" else "${value.longitude}"
            shift = "${value.shift}"
            latitude = value.latitude?.toString() ?: ""
            zoom = "${value.zoom}"
            up = "${value.up}"
        }

    val ready get() = address.isNotBlank() && key.isNotEmpty()
    var problem: String
        get() = about.getString("problem", "")!!
        private set(value) = about.edit().putString("problem", value).apply()
    val fetched get() = about.getLong("fetched", 0)

    /** "oldest-newest": when the satellites took what is in the picture. */
    val taken get() = about.getString("taken", null)

    fun file(w: Int, h: Int) = File(app.filesDir, "view-${w}x$h.jpg")

    /** The picture for this size, or else one for another (after turning the phone). */
    fun best(w: Int, h: Int): File? = file(w, h).takeIf { it.exists() }
        ?: app.filesDir.listFiles { f -> f.name.endsWith(".jpg") }?.maxByOrNull { it.lastModified() }

    /** The whole world in small, for placing the picture. */
    val world = File(app.cacheDir, "world.jpg")

    private fun asked(w: Int, h: Int, place: Place = this.place) = "w=$w&h=$h&${place.query()}"
    private val login get() = listOf(address, user, password, key).hashCode()

    /** The login that the computer said no to: more tries would only lock this phone out. */
    @Volatile private var refused: Int? = null

    /** What a due time belongs to. With anything else in the settings, a picture is due now. */
    private fun whole(w: Int, h: Int) = asked(w, h) + " $login"

    /** Whether the picture for this size shows what the settings say. */
    fun fits(w: Int, h: Int) = file(w, h).exists() && about.getString("what-${w}x$h", "") == asked(w, h)

    /** Milliseconds until it is worth asking for a new picture; null: not before the settings change. */
    fun wait(w: Int, h: Int): Long? {
        if (!ready) return null
        if (about.getString("for-${w}x$h", "") != whole(w, h)) return 0
        val next = about.getLong("next-${w}x$h", 0)
        if (next == Long.MAX_VALUE) return null
        // (A clock that was set back must not stop the pictures.)
        return (next - System.currentTimeMillis()).coerceIn(0, 24 * 3600_000L)
    }

    /** Something changed in the settings: every picture is out of date. */
    fun changed() {
        refused = null
        about.edit().clear().putLong("fetched", fetched).putString("taken", taken).apply()
        tell()
    }

    /** [done] and the listeners hear about it on the main thread. */
    fun fetch(w: Int, h: Int, even: Boolean = false, done: (Exception?) -> Unit = {}) = worker.execute {
        var failed: Exception? = null
        val wait = wait(w, h)
        if (even || wait != null && wait <= 0) {
            failed = try {
                fetchNow(w, h, even)
                null
            } catch (e: Exception) {
                e
            }
        }
        main.post { done(failed); tell() }
    }

    /** A new small world, if the last one is old. If that fails, the real picture says why. */
    fun fetchWorld() = worker.execute {
        if (!ready || System.currentTimeMillis() - world.lastModified() in 0..600_000) return@execute
        try {
            Computer(address, user, password, key).picture("w=2880&h=1440&center=0&q=85", null, world)
            main.post { tell() }
        } catch (_: IOException) {
        }
    }

    @Volatile private var newest = 0

    /** A sharp picture of any place, only to look at. The wallpaper keeps its own. Only the last one asked for counts. */
    fun look(w: Int, h: Int, place: Place, done: (Look) -> Unit) {
        val mine = ++newest
        worker.execute {
            if (mine != newest || !ready || refused == login) return@execute
            try {
                val own = place == this.place && fits(w, h)
                val file = if (own) file(w, h) else File(app.cacheDir, "look.jpg")
                var from = taken
                if (!own) {
                    if (!allowed) throw IOException("No sharp picture: this is mobile data, and that is switched off below.")
                    from = Computer(address, user, password, key).picture(asked(w, h, place), null, file).taken
                    problem = ""
                }
                val look = Look(BitmapFactory.decodeFile(file.path) ?: return@execute, place, file.lastModified(), from)
                main.post { done(look); tell() }
            } catch (e: IOException) {
                if (e is Refused && e.seconds == null) refused = login
                problem = if (e is Refused || e is UnknownKey || !allowed) e.message!! else "The computer can't be reached."
                main.post { tell() }
            }
        }
    }

    private val allowed get() = mobile == "yes" || !app.getSystemService(ConnectivityManager::class.java).isActiveNetworkMetered

    private fun fetchNow(w: Int, h: Int, even: Boolean) {
        val size = "${w}x$h"
        val asked = asked(w, h)
        val whole = whole(w, h)     // (it may change while this waits for the answer)
        fun next(milliseconds: Long?) = about.edit().putString("for-$size", whole)
            .putLong("next-$size", milliseconds?.let { System.currentTimeMillis() + it } ?: Long.MAX_VALUE).apply()
        if (!even && !allowed) {
            next(5 * 60_000L)
            return
        }
        try {
            val tag = about.getString("tag-$size", null)?.takeIf { about.getString("what-$size", "") == asked }
            val answer = Computer(address, user, password, key).picture(asked, tag, file(w, h))
            about.edit().putString("tag-$size", answer.tag).putString("what-$size", asked)
                .putLong("fetched", System.currentTimeMillis()).putString("taken", answer.taken)
                .putInt("failures", 0).putString("problem", "").apply()
            val every = minutes.toLong() * 60_000
            next(if (answer.again > 0) minOf(every, answer.again * 1000) else every)
        } catch (e: Refused) {
            problem = e.message!!
            if (e.seconds == null) refused = login
            next(e.seconds?.times(1000))
            throw e
        } catch (e: UnknownKey) {
            problem = e.message!!
            next(null)
            throw e
        } catch (e: IOException) {
            val failures = about.getInt("failures", 0)
            about.edit().putInt("failures", failures + 1).apply()
            problem = "The computer can't be reached."
            next(60_000L * (1L shl failures.coerceAtMost(4)))   // 1, 2, 4, 8, then 16 minutes
            throw e
        }
    }

    fun listen(what: () -> Unit) { listeners += what }
    fun leave(what: () -> Unit) { listeners -= what }
    private fun tell() = listeners.toList().forEach { it() }

    private inner class Text(val name: String, val before: String = "") {
        operator fun getValue(self: Any?, property: Any?): String = settings.getString(name, before)!!
        operator fun setValue(self: Any?, property: Any?, value: String) = settings.edit().putString(name, value).apply()
    }

    companion object {
        private var one: Pictures? = null
        fun of(context: Context) = one ?: Pictures(context.applicationContext).also { one = it }
    }
}
