package com.geckogates.earthwall

import android.app.Activity
import android.app.AlertDialog
import android.app.WallpaperManager
import android.content.ActivityNotFoundException
import android.content.ComponentName
import android.content.Intent
import android.graphics.BitmapFactory
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.text.format.DateFormat
import android.view.View
import android.view.WindowInsets
import android.view.WindowInsetsController
import android.view.WindowManager
import android.widget.AdapterView
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.SeekBar
import android.widget.Spinner
import android.widget.TextView
import android.window.OnBackInvokedCallback
import android.window.OnBackInvokedDispatcher
import java.util.Date
import kotlin.math.abs

/** The settings, and the Earth to look around on. The wallpaper stays as it is until "Use this view". */
class MainActivity : Activity() {
    private lateinit var pictures: Pictures
    private val news: () -> Unit = { show() }
    private var place = Place()     // what is on the screen here
    private var shown = 0L          // which files are, too
    private var worldShown = 0L

    override fun onCreate(state: Bundle?) {
        super.onCreate(state)
        pictures = Pictures.of(this)
        place = state?.getSerializable("place", Place::class.java) ?: pictures.place
        window.setDecorFitsSystemWindows(false)
        window.attributes.layoutInDisplayCutoutMode = WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_ALWAYS
        setContentView(R.layout.main)
        findViewById<View>(R.id.all).setOnApplyWindowInsetsListener { view, insets ->
            val edge = insets.getInsets(WindowInsets.Type.systemBars() or WindowInsets.Type.ime() or WindowInsets.Type.displayCutout())
            view.setPadding(edge.left, edge.top, edge.right, edge.bottom)
            WindowInsets.CONSUMED
        }
        text(R.id.address).setText(pictures.address)
        text(R.id.user).setText(pictures.user)
        text(R.id.password).setText(pictures.password)
        findViewById<Button>(R.id.connect).setOnClickListener { connect() }
        findViewById<Button>(R.id.keep).setOnClickListener { keep() }
        findViewById<Button>(R.id.use).setOnClickListener { keep(); use() }

        choice(R.id.shape, if (place.globe) "globe" else "flat",
            "flat" to "Flat map", "globe" to "Globe") { put(place.copy(globe = it == "globe", latitude = null)) }
        choice(R.id.middle, if (place.followsSun) "sun" else "place",
            "sun" to "Follow the day side", "place" to "Always the same place") {
            put(place.copy(followsSun = it == "sun", longitude = Math.round(place.middle().first).toDouble()))
        }
        bar(R.id.across) { val to = it - 180.0; if (place.followsSun) place.copy(shift = to) else place.copy(longitude = to) }
        bar(R.id.up) { place.copy(latitude = (it - 90.0).takeIf { to -> to != 0.0 || place.globe }) }
        bar(R.id.zoom) { place.copy(zoom = (it + 5) / 10.0) }
        bar(R.id.rise) { place.copy(up = it - 100.0) }
        findViewById<Button>(R.id.back).setOnClickListener { put(place.copy(shift = 0.0, latitude = null, zoom = 1.0, up = 0.0)) }
        earth.onMoved = { put(it) }
        earth.onTap = { fill(true) }
        full.onMoved = { put(it) }
        full.onTap = { fill(false) }
        full.addOnLayoutChangeListener { _, left, top, right, bottom, _, _, _, _ ->
            val sharp = full.look?.picture
            if (filled && (sharp?.width != right - left || sharp.height != bottom - top)) {     // the phone was turned
                main.removeCallbacks(settled)
                main.postDelayed(settled, 300)
            }
        }
        if (state?.getBoolean("filled") == true) full.post { fill(true) }
        val (w, h) = screen()
        earth.ratio = w.toFloat() / h
        choice(R.id.every, pictures.minutes, *listOf("10", "15", "20", "30", "60")
            .map { it to "New picture every $it minutes" }.toTypedArray()) { pictures.minutes = it; changed() }
        findViewById<CheckBox>(R.id.mobile).apply {
            isChecked = pictures.mobile == "yes"
            setOnCheckedChangeListener { _, on -> pictures.mobile = if (on) "yes" else "no"; changed() }
        }
    }

    override fun onStart() {
        super.onStart()
        pictures.listen(news)
        bars()
        show()
        pictures.fetchWorld()
        val (w, h) = screen()
        if (pictures.wait(w, h) == 0L) pictures.fetch(w, h)
    }

    override fun onStop() {
        pictures.leave(news)
        super.onStop()
    }

    override fun onSaveInstanceState(state: Bundle) {
        super.onSaveInstanceState(state)
        state.putSerializable("place", place)
        state.putBoolean("filled", filled)
    }

    private fun text(id: Int) = findViewById<EditText>(id)

    private val earth get() = findViewById<EarthView>(R.id.picture)
    private val full get() = findViewById<EarthView>(R.id.full)
    private val filled get() = full.visibility == View.VISIBLE
    private val main = Handler(Looper.getMainLooper())
    private val settled = Runnable { sharpen() }

    /** Shows it there at once, and fetches the sharp picture when it has stood still for a second. */
    private fun put(to: Place) {
        if (to == place) return
        place = to
        if (filled) full.place = to else {
            bars()
            show()
        }
        main.removeCallbacks(settled)
        main.postDelayed(settled, 1000)
    }

    private fun sharpen() {
        val (w, h) = if (filled) full.width to full.height else screen()
        pictures.look(w, h, place) {
            earth.look = it
            full.look = it
        }
    }

    private val back = OnBackInvokedCallback { fill(false) }

    /** The Earth on the whole screen, or the settings again. */
    private fun fill(on: Boolean) {
        if (on == filled) return
        earth.rest()
        full.rest()
        val edges = window.insetsController
        if (on) {
            currentFocus?.clearFocus()      // else the page comes back scrolled to that field
            full.place = place
            full.look = earth.look
            full.world = earth.world
            full.visibility = View.VISIBLE
            edges?.systemBarsBehavior = WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
            edges?.hide(WindowInsets.Type.systemBars() or WindowInsets.Type.ime())
            onBackInvokedDispatcher.registerOnBackInvokedCallback(OnBackInvokedDispatcher.PRIORITY_DEFAULT, back)
        } else {
            full.visibility = View.GONE
            edges?.show(WindowInsets.Type.systemBars())
            onBackInvokedDispatcher.unregisterOnBackInvokedCallback(back)
            findViewById<View>(R.id.all).run { post { scrollTo(0, 0) } }
            bars()
            show()
        }
    }

    /** What is on the screen here goes on the wallpaper. */
    private fun keep() {
        if (place == pictures.place) return
        pictures.place = place
        changed()
    }

    private fun bar(id: Int, to: (Int) -> Place) = findViewById<SeekBar>(id).setOnSeekBarChangeListener(
        object : SeekBar.OnSeekBarChangeListener {
            override fun onProgressChanged(bar: SeekBar, value: Int, byHand: Boolean) { if (byHand) put(to(value)) }
            override fun onStartTrackingTouch(bar: SeekBar) {}
            override fun onStopTrackingTouch(bar: SeekBar) {}
        })

    /** The bars and the picture say what the settings say. */
    private fun bars() {
        val now = place
        earth.place = now
        val lat = now.middle().second
        fun degrees(value: Double, plus: String, minus: String) =
            Math.round(abs(value)).let { if (it == 0L) "0°" else "$it° ${if (value > 0) plus else minus}" }
        val across = if (now.followsSun) now.shift else now.longitude
        findViewById<SeekBar>(R.id.across).progress = Math.round(across).toInt() + 180
        findViewById<TextView>(R.id.acrossText).text =
            (if (now.followsSun) "Shifted from the sun: " else "Longitude: ") + degrees(across, "east", "west")
        findViewById<SeekBar>(R.id.up).progress = Math.round(lat).toInt() + 90
        findViewById<TextView>(R.id.upText).text = "Latitude: " + degrees(lat, "north", "south")
        findViewById<SeekBar>(R.id.zoom).progress = Math.round(now.zoom * 10).toInt() - 5
        val up = Math.round(now.up).toInt()
        for (id in listOf(R.id.rise, R.id.riseText)) findViewById<View>(id).visibility = if (now.globe) View.VISIBLE else View.GONE
        findViewById<SeekBar>(R.id.rise).progress = up + 100
        findViewById<TextView>(R.id.riseText).text = "Up or down on the screen: " +
            (if (up == 0) "middle" else "${abs(up)}% ${if (up > 0) "up" else "down"}")
        findViewById<TextView>(R.id.zoomText).text = "Zoom: %.1fx".format(now.zoom)
    }

    private fun choice(id: Int, now: String, vararg options: Pair<String, String>, chosen: (String) -> Unit) {
        val spinner = findViewById<Spinner>(id)
        spinner.adapter = ArrayAdapter(this, android.R.layout.simple_spinner_item, options.map { it.second })
            .apply { setDropDownViewResource(android.R.layout.simple_spinner_dropdown_item) }
        var before = options.indexOfFirst { it.first == now }.coerceAtLeast(0)
        spinner.setSelection(before, false)
        spinner.onItemSelectedListener = object : AdapterView.OnItemSelectedListener {
            override fun onItemSelected(list: AdapterView<*>, view: View?, index: Int, row: Long) {
                if (index == before) return
                before = index
                chosen(options[index].first)
            }

            override fun onNothingSelected(list: AdapterView<*>) {}
        }
    }

    /** The size of the wallpaper: the whole screen, upright. */
    private fun screen(): Pair<Int, Int> {
        val all = windowManager.maximumWindowMetrics.bounds
        return minOf(all.width(), all.height()) to maxOf(all.width(), all.height())
    }

    private fun changed() {
        pictures.changed()
        val (w, h) = screen()
        if (pictures.ready) pictures.fetch(w, h)
    }

    private fun connect() {
        val address = text(R.id.address).text.toString().trim()
        if (address.isEmpty()) {
            say("Type the address from the Remote tab.")
            return
        }
        val whole = Computer.whole(address)
        text(R.id.address).setText(whole)
        if (whole != pictures.address) pictures.key = ""
        pictures.address = whole
        pictures.user = text(R.id.user).text.toString().trim()
        pictures.password = text(R.id.password).text.toString().trim()
        pictures.changed()
        say("Connecting...")
        val button = findViewById<Button>(R.id.connect).apply { isEnabled = false }
        val (w, h) = screen()
        pictures.fetch(w, h, even = true) { failed ->
            button.isEnabled = true
            if (failed == null) pictures.fetchWorld()
            if (failed is UnknownKey && !isFinishing) ask(failed)
        }
    }

    private fun ask(unknown: UnknownKey) {
        AlertDialog.Builder(this)
            .setTitle("Is this your computer?")
            .setMessage("${pictures.address} shows this code:\n\n${unknown.code}\n\nCompare it with \"This computer's code\" in EarthWall's " +
                "Remote tab. Only if it is the same are you really talking to your computer. The password hasn't been sent yet.")
            .setPositiveButton("It's the same") { _, _ -> pictures.key = unknown.key; connect() }
            .setNegativeButton("It's different", null)
            .show()
    }

    private fun use() {
        try {
            startActivity(Intent(WallpaperManager.ACTION_CHANGE_LIVE_WALLPAPER).putExtra(
                WallpaperManager.EXTRA_LIVE_WALLPAPER_COMPONENT, ComponentName(this, EarthWallpaper::class.java)))
        } catch (_: ActivityNotFoundException) {
            say("This phone has no screen for live wallpapers.")
        }
    }

    private fun say(what: String) { findViewById<TextView>(R.id.state).text = what }

    private fun show() {
        val (w, h) = screen()
        val kept = place == pictures.place
        val file = pictures.file(w, h)
        if (kept && pictures.fits(w, h) && file.lastModified() != shown) {
            shown = file.lastModified()
            sharpen()
        }
        if (pictures.world.lastModified() != worldShown) {
            worldShown = pictures.world.lastModified()
            earth.world = BitmapFactory.decodeFile(pictures.world.path)
            full.world = earth.world
        }
        val look = earth.look
        earth.visibility = if (look != null || earth.world != null) View.VISIBLE else View.GONE
        findViewById<View>(R.id.pictureBox).visibility = if (pictures.ready) View.VISIBLE else View.GONE
        findViewById<View>(R.id.use).isEnabled = pictures.ready
        findViewById<View>(R.id.keep).visibility = if (pictures.ready && !kept) View.VISIBLE else View.GONE
        fun clock(milliseconds: Long) = DateFormat.getTimeFormat(this).format(Date(milliseconds))
        val taken = look?.taken?.split("-")?.mapNotNull { it.toLongOrNull() }
        say(when {
            !pictures.ready -> pictures.problem.ifEmpty { "Not connected to your computer yet." }
            pictures.problem.isNotEmpty() -> pictures.problem
            look == null || look.place != place -> "Quick view. The sharp one follows when you stop."
            !kept -> "Only here so far: your wallpaper stays as it is."
            taken?.size == 2 -> "Fetched at ${clock(look.time)}. The satellites took it from " +
                "${clock(taken[0] * 1000)} to ${clock(taken[1] * 1000)}."
            else -> "Fetched at ${clock(look.time)}."
        })
    }
}
