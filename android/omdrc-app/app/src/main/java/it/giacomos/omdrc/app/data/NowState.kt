package it.giacomos.omdrc.app.data

import org.json.JSONObject

/** Parsed GET /now: what the box is playing - the music, or the film the
 *  video remote is showing - the DRC in use, and the token that names
 *  this state, to ask the box to answer only once it changes. */
data class NowState(
    val token: String,
    val music: Music,
    val drc: Drc,
    val video: Video?,
) {
    data class Music(
        val state: String,
        val title: String,
        val artist: String,
        val album: String,
        val line1: String,
        val edition: String,
        val art: String,
        val rate: Int?,
        val bits: Int?,
        val renderer: String,
        /** Seconds into the track when the box answered, and its length. */
        val elapsed: Double?,
        val duration: Double?,
        /** The DR log's figures for this track and its album, if stored. */
        val drTrack: Int?,
        /** The track's figure is final: measured or heard to the end, or
         *  from the album's dr14.txt; not from a partial listen. */
        val drTrackExact: Boolean,
        val drAlbum: Int?,
        val drAlbumExact: Boolean,
        /** The box answered but MPD did not: the daemon is not running, and
         *  mpdStart is the box's own command to start it. */
        val mpdDown: Boolean = false,
        val mpdStart: String? = null,
    )

    data class Drc(
        val running: Boolean,
        /** BruteFIR's output rate. */
        val rate: Int?,
        val geometry: String?,
        val description: String?,
        val attenuationDb: Double?,
        val headroomSafe: Boolean?,
    )

    data class Video(
        val title: String,
        val year: String,
        val director: String,
        val runtime: String,
        val genre: String,
        val rating: String,
        val paused: Boolean,
        val art: String,
    )

    companion object {
        fun parse(json: JSONObject): NowState {
            val music = json.optJSONObject("music") ?: JSONObject()
            val drc = json.optJSONObject("drc") ?: JSONObject()
            val video = json.optJSONObject("video")
            return NowState(
                token = json.optString("token"),
                music = Music(
                    state = music.optString("state", "stop"),
                    title = music.optString("title"),
                    artist = music.optString("artist"),
                    album = music.optString("album"),
                    line1 = music.optString("line1"),
                    edition = music.optString("edition"),
                    art = music.optString("art"),
                    rate = music.optIntOrNull("rate"),
                    bits = music.optIntOrNull("bits"),
                    renderer = music.optString("renderer"),
                    elapsed = if (music.isNull("elapsed")) null else music.optDouble("elapsed"),
                    duration = if (music.isNull("duration")) null else music.optDouble("duration"),
                    drTrack = music.optJSONObject("dr")?.optIntOrNull("track"),
                    drTrackExact = music.optJSONObject("dr")?.optBoolean("track_exact", false) == true,
                    drAlbum = music.optJSONObject("dr")?.optIntOrNull("album"),
                    drAlbumExact = music.optJSONObject("dr")?.optString("album_kind") == "exact",
                    mpdDown = music.optBoolean("mpd_down", false),
                    mpdStart = music.optStringOrNull("mpd_start"),
                ),
                drc = Drc(
                    running = drc.optBoolean("running", false),
                    rate = drc.optIntOrNull("rate"),
                    geometry = drc.optStringOrNull("geometry"),
                    description = drc.optStringOrNull("description") ?: drc.optStringOrNull("design_id"),
                    attenuationDb = if (drc.isNull("effective_attenuation_db")) null
                    else drc.optDouble("effective_attenuation_db"),
                    headroomSafe = if (drc.isNull("headroom_safe")) null else drc.optBoolean("headroom_safe"),
                ),
                video = video?.let {
                    Video(
                        title = it.optString("title"),
                        year = it.optString("year"),
                        director = it.optString("director"),
                        runtime = it.optString("runtime"),
                        genre = it.optString("genre"),
                        rating = it.optString("rating"),
                        paused = it.optBoolean("paused", false),
                        art = it.optString("art"),
                    )
                },
            )
        }
    }
}
