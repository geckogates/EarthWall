package com.geckogates.earthwall

import android.annotation.SuppressLint
import android.content.Context
import android.graphics.Bitmap
import android.graphics.BitmapShader
import android.graphics.Canvas
import android.graphics.Paint
import android.graphics.RuntimeShader
import android.graphics.Shader
import android.os.SystemClock
import android.util.AttributeSet
import android.view.MotionEvent
import android.view.VelocityTracker
import android.view.View
import kotlin.math.abs
import kotlin.math.cos
import kotlin.math.exp
import kotlin.math.hypot
import kotlin.math.max
import kotlin.math.min

/** A picture from the computer, when it was fetched, and when the satellites took it ("oldest-newest"). */
class Look(val picture: Bitmap, val place: Place, val time: Long, val taken: String?) {
    /** (What follows the sun moves on, the picture doesn't.) */
    val middle = place.middle(time)
}

/**
 * The Earth, to be dragged, spun and pinched. While it moves, the graphics chip draws it: out of one small picture of
 * the whole world, and where it is still in sight, the last sharp one from the computer.
 */
class EarthView(context: Context, attributes: AttributeSet) : View(context, attributes) {
    /** Width / height; 0: fills what room there is. */
    var ratio = 0f
        set(value) { field = value; requestLayout() }
    var place = Place()
        set(value) { if (field != value) { field = value; invalidate() } }
    var world: Bitmap? = null
        set(value) {
            if (field === value) return
            field = value
            value?.let {
                shader.setInputShader("world", BitmapShader(it, Shader.TileMode.REPEAT, Shader.TileMode.CLAMP).smooth())
                shader.setFloatUniform("worldSize", it.width.toFloat(), it.height.toFloat())
            }
            invalidate()
        }
    var look: Look? = null
        set(value) {
            if (field === value) return
            field = value
            value?.let {
                shader.setInputShader("sharp", BitmapShader(it.picture, Shader.TileMode.CLAMP, Shader.TileMode.CLAMP).smooth())
                shader.setFloatUniform("sharpSize", it.picture.width.toFloat(), it.picture.height.toFloat())
            }
            invalidate()
        }

    /** Hears where the user moves it. */
    var onMoved: (Place) -> Unit = {}
    var onTap: () -> Unit = {}

    private val shader = RuntimeShader(DRAW)
    private val paint = Paint()

    init {
        val nothing = Bitmap.createBitmap(1, 1, Bitmap.Config.ARGB_8888)
        for (name in listOf("world", "sharp")) {
            shader.setInputShader(name, BitmapShader(nothing, Shader.TileMode.CLAMP, Shader.TileMode.CLAMP))
            shader.setFloatUniform(name + "Size", 1f, 1f)
        }
    }

    private fun BitmapShader.smooth() = apply { filterMode = BitmapShader.FILTER_MODE_LINEAR }

    override fun onMeasure(width: Int, height: Int) {
        val wide = MeasureSpec.getSize(width)
        val high = MeasureSpec.getSize(height)
        if (ratio <= 0) return setMeasuredDimension(wide, high)
        val fits = min(high, (wide / ratio).toInt())
        setMeasuredDimension((fits * ratio).toInt(), fits)
    }

    /** Pixels per degree in the middle of a picture this big. */
    private fun degree(p: Place, w: Int, h: Int) =
        if (p.globe) Math.toRadians(min(w, h) / 2.0 * p.zoom) else h * p.zoom / 180

    override fun onDraw(canvas: Canvas) {
        val (lon, lat) = place.middle()
        shader.setFloatUniform("size", width.toFloat(), height.toFloat())
        shader.setFloatUniform("globe", if (place.globe) 1f else 0f)
        shader.setFloatUniform("middle", Math.toRadians(lon).toFloat(), Math.toRadians(lat).toFloat())
        shader.setFloatUniform("scale", (Math.toRadians(1.0) / degree(place, width, height)).toFloat())
        shader.setFloatUniform("up", if (place.globe) (place.up / 100).toFloat() else 0f)
        shader.setFloatUniform("worldOn", if (world == null) 0f else 1f)
        val seen = look
        shader.setFloatUniform("sharpOn", if (seen == null) 0f else 1f)
        if (seen != null) {
            val alike = abs(seen.picture.width.toFloat() / seen.picture.height * height / width - 1) < 0.02
            shader.setFloatUniform("exact", if (alike && seen.place == place) 1f else 0f)
            shader.setFloatUniform("sharpGlobe", if (seen.place.globe) 1f else 0f)
            shader.setFloatUniform("sharpMiddle", Math.toRadians(seen.middle.first).toFloat(), Math.toRadians(seen.middle.second).toFloat())
            shader.setFloatUniform("sharpUp", if (seen.place.globe) (seen.place.up / 100).toFloat() else 0f)
            shader.setFloatUniform("sharpScale",
                (Math.toRadians(1.0) / degree(seen.place, seen.picture.width, seen.picture.height)).toFloat())
        }
        paint.shader = shader
        canvas.drawRect(0f, 0f, width.toFloat(), height.toFloat(), paint)
    }

    // ---------------------------------------------------------------- fingers

    private var fromX = 0f          // where they were, how far apart, and what was in the middle then
    private var fromY = 0f
    private var apart = 0f
    private var fromLon = 0.0
    private var fromLat = 0.0
    private var fromZoom = 1.0
    private var fromUp = 0.0
    private var moving = false
    private var several = false
    private var pageScrolls = false
    private var speed: VelocityTracker? = null

    private fun fingers(event: MotionEvent, without: Int = -1): Triple<Float, Float, Float> {
        val down = (0 until event.pointerCount).filter { it != without }
        val x = down.map { event.getX(it) }.average().toFloat()
        val y = down.map { event.getY(it) }.average().toFloat()
        val far = if (down.size < 2) 0f
            else hypot(event.getX(down[0]) - event.getX(down[1]), event.getY(down[0]) - event.getY(down[1]))
        return Triple(x, y, far)
    }

    private fun hold(event: MotionEvent, without: Int = -1) {
        val (x, y, far) = fingers(event, without)
        hold(x, y, far)
    }

    private fun hold(x: Float, y: Float, far: Float) {
        fromX = x
        fromY = y
        apart = far
        val (lon, lat) = place.middle()
        fromLon = lon
        fromLat = lat
        fromZoom = place.zoom
        fromUp = place.up
    }

    /** What was under the fingers stays under them. */
    private fun move(x: Float, y: Float, far: Float) {
        val zoom = if (apart > 0 && far > 0) (fromZoom * far / apart).coerceIn(0.5, 8.0) else fromZoom
        if (place.globe && far > 0) {       // two fingers move the globe, one spins it
            val up = (fromUp - 100 * (y - fromY) / height).coerceIn(-100.0, 100.0)
            place = place.copy(zoom = Math.round(zoom * 100) / 100.0, up = if (abs(up) < 3) 0.0 else Math.round(up * 10) / 10.0)
            onMoved(place)
            return
        }
        val before = degree(place.copy(zoom = fromZoom), width, height)
        val now = degree(place.copy(zoom = zoom), width, height)
        val lon: Double
        var lat: Double
        if (place.globe) {
            lon = fromLon - (x - fromX) / now / max(0.3, cos(Math.toRadians(fromLat)))
            lat = fromLat + (y - fromY) / now
        } else {
            lon = fromLon + (fromX - width / 2) / before - (x - width / 2) / now
            lat = fromLat - (fromY - height / 2) / before + (y - height / 2) / now
            // No pole into the picture, unless the bar for the latitude put it there.
            val reach = max(0.0, 90 - 90 / zoom).let { if (abs(fromLat) > 90 - 90 / fromZoom + 0.1) max(it, abs(fromLat)) else it }
            lat = lat.coerceIn(-reach, reach)
        }
        place = place.at(lon, lat, zoom)
        onMoved(place)
    }

    @SuppressLint("ClickableViewAccessibility")    // the bars on the page do the same
    override fun onTouchEvent(event: MotionEvent): Boolean {
        if (event.actionMasked == MotionEvent.ACTION_DOWN) speed = VelocityTracker.obtain()
        speed?.addMovement(event)
        when (event.actionMasked) {
            MotionEvent.ACTION_DOWN -> {
                removeCallbacks(roll)
                // A map that just fills the picture has nowhere to go up or down: there the page scrolls.
                pageScrolls = ratio > 0 && !place.globe && place.zoom <= 1
                parent.requestDisallowInterceptTouchEvent(!pageScrolls)
                moving = false
                several = false
                hold(event)
            }
            MotionEvent.ACTION_POINTER_DOWN -> {
                parent.requestDisallowInterceptTouchEvent(true)
                several = true
                hold(event)
            }
            MotionEvent.ACTION_POINTER_UP -> hold(event, event.actionIndex)
            MotionEvent.ACTION_MOVE -> {
                val (x, y, far) = fingers(event)
                if (!moving && !several) {
                    if (hypot(x - fromX, y - fromY) < 6 * resources.displayMetrics.density) return true
                    if (pageScrolls && abs(y - fromY) > abs(x - fromX)) return true
                    parent.requestDisallowInterceptTouchEvent(true)
                    hold(event)     // from here, so that it doesn't jump
                }
                moving = true
                if (several && far == 0f && place.globe) return true    // the last of two fingers
                move(x, y, far)
            }
            MotionEvent.ACTION_UP -> {
                if (!moving && !several) onTap()
                speed?.computeCurrentVelocity(1000)
                rollX = speed?.xVelocity ?: 0f
                rollY = speed?.yVelocity ?: 0f
                if (moving && !several && hypot(rollX, rollY) > 300) {
                    rollAt = SystemClock.uptimeMillis()
                    postOnAnimation(roll)
                }
            }
        }
        if (event.actionMasked == MotionEvent.ACTION_UP || event.actionMasked == MotionEvent.ACTION_CANCEL) {
            speed?.recycle()
            speed = null
        }
        return true
    }

    // It rolls on for a moment when it is let go in motion.
    private var rollX = 0f
    private var rollY = 0f
    private var rollAt = 0L
    private val roll = object : Runnable {
        override fun run() {
            val now = SystemClock.uptimeMillis()
            val seconds = (now - rollAt).coerceIn(1, 50) / 1000f
            rollAt = now
            hold(0f, 0f, 0f)
            move(rollX * seconds, rollY * seconds, 0f)
            val less = exp(-3.5f * seconds)
            rollX *= less
            rollY *= less
            if (hypot(rollX, rollY) > 40) postOnAnimation(this)
        }
    }

    /** Stands still. */
    fun rest() = removeCallbacks(roll)

    private companion object {
        /** Runs for every pixel: which place on Earth is it, and how does that look? Angles in radians. */
        const val DRAW = """
uniform shader world;
uniform shader sharp;
uniform float2 size;
uniform float2 worldSize;
uniform float2 sharpSize;
uniform float globe;
uniform float2 middle;
uniform float scale;        // of a pixel: an angle on the map, a part of the globe's radius
uniform float up;           // the globe is moved, in picture heights
uniform float worldOn;
uniform float sharpOn;
uniform float exact;        // the sharp picture shows just this
uniform float sharpGlobe;
uniform float2 sharpMiddle;
uniform float sharpScale;
uniform float sharpUp;
const float PI = 3.14159265;

half4 main(float2 p) {
    if (sharpOn > 0 && exact > 0) return sharp.eval(p * sharpSize / size);
    half4 quick = half4(0, 0, 0, 1);
    float2 d = float2(p.x - size.x / 2, size.y * (0.5 - up) - p.y) * scale;
    float lon = middle.x + d.x;
    float lat = middle.y + d.y;
    bool there = abs(lat) <= PI / 2;
    if (globe > 0) {
        float left = 1 - dot(d, d);
        there = left > 0;
        float z = sqrt(max(left, 0));
        float s = sin(middle.y);
        float c = cos(middle.y);
        lon = middle.x + atan(d.x, z * c - d.y * s);
        lat = asin(clamp(z * s + d.y * c, -1, 1));
    }
    if (there) {
        if (worldOn > 0) quick = world.eval(float2((lon + PI) / (2 * PI), (PI / 2 - lat) / PI) * worldSize);
        if (sharpOn > 0) {
            float east = mod(lon - sharpMiddle.x + PI, 2 * PI) - PI;
            float2 at = float2(east, sharpMiddle.y - lat);
            float much = 1;
            if (sharpGlobe > 0) {
                float s = sin(sharpMiddle.y);
                float c = cos(sharpMiddle.y);
                float n = sin(lat);
                float e = cos(lat);
                at = float2(e * sin(east), e * cos(east) * s - n * c);
                much = smoothstep(0.35, 0.6, n * s + e * cos(east) * c);
            }
            at = at / sharpScale + sharpSize * float2(0.5, 0.5 - sharpUp);
            float2 edge = min(at, sharpSize - at) / 24;
            much *= clamp(min(edge.x, edge.y), 0, 1);
            if (much > 0) quick = mix(quick, sharp.eval(at), half(much));
        }
    }
    return quick;
}
"""
    }
}
