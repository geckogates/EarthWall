package com.geckogates.earthwall

import java.io.Serializable
import kotlin.math.abs
import kotlin.math.asin
import kotlin.math.atan2
import kotlin.math.cos
import kotlin.math.sin

/** Which part of the Earth is in the picture. The same words as in the link: see earthwall/remote.py. */
data class Place(
    val globe: Boolean = false,
    val followsSun: Boolean = true,
    /** The middle, if it doesn't follow the sun. */
    val longitude: Double = -95.0,
    /** Degrees east of the sun, if it does. */
    val shift: Double = 0.0,
    /** Null: the equator, or on a globe that follows the sun, its latitude. */
    val latitude: Double? = null,
    val zoom: Double = 1.0,
    /** How far the globe is above the middle of the picture, in percent of its height. */
    val up: Double = 0.0,
) : Serializable {
    fun query() = "shape=${if (globe) "globe" else "flat"}&center=${if (followsSun) "sun" else "$longitude"}" +
        (if (followsSun && shift != 0.0) "&shift=$shift" else "") +
        (if (latitude != null) "&lat=$latitude" else "") + (if (zoom != 1.0) "&zoom=$zoom" else "") +
        (if (globe && up != 0.0) "&up=$up" else "")

    /** Longitude and latitude of the middle, now or at another moment. */
    fun middle(time: Long = System.currentTimeMillis()): Pair<Double, Double> {
        val (lon, lat) = sun(time)
        return turn(if (followsSun) lon + shift else longitude) to (latitude ?: if (globe && followsSun) lat else 0.0)
    }

    /** With this in the middle. What follows the sun goes on doing so, shifted. */
    fun at(lon: Double, lat: Double, zoom: Double = this.zoom): Place {
        val north = round(lat.coerceIn(-90.0, 90.0))
        val untouched = latitude == null && abs(lat - middle().second) < 0.02
        return copy(
            longitude = if (followsSun) longitude else round(turn(lon)),
            shift = if (followsSun) round(turn(lon - sun(System.currentTimeMillis()).first)) else shift,
            latitude = if (untouched || north == 0.0 && !globe) null else north,
            zoom = round(zoom.coerceIn(0.5, 8.0)),
        )
    }

    companion object {
        private fun round(value: Double) = Math.round(value * 1000) / 1000.0

        /** Between -180 and 180. */
        fun turn(degrees: Double) = ((degrees + 180) % 360 + 360) % 360 - 180

        /** Where the sun is highest, to half a degree: longitude, latitude. */
        fun sun(milliseconds: Long): Pair<Double, Double> {
            val days = milliseconds / 86_400_000.0 - 10_957.5    // since noon on January 1st, 2000
            val g = Math.toRadians(357.529 + 0.98560028 * days)
            val along = Math.toRadians(280.459 + 0.98564736 * days + 1.915 * sin(g) + 0.020 * sin(2 * g))
            val tilt = Math.toRadians(23.439)
            val east = Math.toDegrees(atan2(cos(tilt) * sin(along), cos(along)))
            return turn(east - 280.46062 - 360.98564737 * days) to Math.toDegrees(asin(sin(tilt) * sin(along)))
        }
    }
}
