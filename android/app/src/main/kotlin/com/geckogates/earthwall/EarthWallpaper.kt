package com.geckogates.earthwall

import android.app.WallpaperColors
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.RectF
import android.os.Handler
import android.os.Looper
import android.service.wallpaper.WallpaperService
import android.util.TypedValue
import android.view.SurfaceHolder

/**
 * Shows the last picture and fetches the next one when it is due. All of that only while the wallpaper can be seen:
 * with the screen off or an app in front, nothing runs.
 */
class EarthWallpaper : WallpaperService() {
    override fun onCreateEngine(): Engine = Earth()

    private inner class Earth : Engine() {
        private val pictures = Pictures.of(this@EarthWallpaper)
        private val main = Handler(Looper.getMainLooper())
        private val look = Runnable { look() }
        private val news: () -> Unit = { if (isVisible) look() }
        private var w = 0
        private var h = 0
        private var drawn = ""      // which picture is on the screen
        private var fetching = false

        override fun onCreate(holder: SurfaceHolder) {
            super.onCreate(holder)
            setOffsetNotificationsEnabled(false)    // it doesn't move with the home screen's pages
            pictures.listen(news)
        }

        override fun onDestroy() {
            pictures.leave(news)
            main.removeCallbacks(look)
            super.onDestroy()
        }

        override fun onSurfaceChanged(holder: SurfaceHolder, format: Int, width: Int, height: Int) {
            super.onSurfaceChanged(holder, format, width, height)
            w = width
            h = height
            drawn = ""
            if (isVisible) look() else draw()
        }

        override fun onSurfaceRedrawNeeded(holder: SurfaceHolder) {
            super.onSurfaceRedrawNeeded(holder)
            drawn = ""
            draw()
        }

        override fun onVisibilityChanged(visible: Boolean) {
            main.removeCallbacks(look)
            if (visible) look()
        }

        private fun look() {
            main.removeCallbacks(look)
            if (w == 0) return
            draw()
            val wait = pictures.wait(w, h) ?: return
            if (wait > 0) {
                main.postDelayed(look, wait)
            } else if (!fetching) {
                fetching = true
                pictures.fetch(w, h) { fetching = false }   // then `news` comes
            }
        }

        private fun draw() {
            val file = pictures.best(w, h)
            val what = file?.let { "${it.name} ${it.lastModified()}" } ?: "none ${pictures.problem}"
            if (w == 0 || what == drawn) return
            val picture = file?.let { BitmapFactory.decodeFile(it.path) }
            val canvas = try {
                surfaceHolder.lockHardwareCanvas()
            } catch (_: IllegalStateException) {
                null    // the surface is gone
            } ?: return
            try {
                canvas.drawColor(getColor(R.color.night))
                if (picture != null) fill(canvas, picture) else hint(canvas)
            } finally {
                surfaceHolder.unlockCanvasAndPost(canvas)
            }
            drawn = what
        }

        /** Over the whole screen; exact, unless the picture is one for another size. */
        private fun fill(canvas: Canvas, picture: Bitmap) {
            val k = maxOf(w / picture.width.toFloat(), h / picture.height.toFloat())
            val x = (w - picture.width * k) / 2
            val y = (h - picture.height * k) / 2
            canvas.drawBitmap(picture, null, RectF(x, y, x + picture.width * k, y + picture.height * k),
                Paint(Paint.FILTER_BITMAP_FLAG))
        }

        private fun hint(canvas: Canvas) {
            val paint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
                color = getColor(R.color.dim)
                textAlign = Paint.Align.CENTER
                textSize = TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_SP, 16f, resources.displayMetrics)
            }
            val text = if (pictures.ready) pictures.problem.ifEmpty { "Getting the first picture..." }
                else "Open EarthWall and connect it to your computer."
            canvas.drawText(text, w / 2f, h / 2f, paint)
        }

        /** Always the same, so that Android doesn't recolour the phone with every picture. */
        override fun onComputeColors() =
            WallpaperColors(Color.valueOf(0xFF1D3552.toInt()), Color.valueOf(0xFF6DB3E8.toInt()), Color.valueOf(0xFFDFE7EE.toInt()))
    }
}
