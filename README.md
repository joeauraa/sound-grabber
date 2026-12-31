# sound-grabber

Two tabs: صوت and فيديو. Paste a link, pick what you want, get the file.

One WSGI app in `api/audio.py` (stdlib + yt-dlp + ffmpeg):

- `POST {"action":"formats","url":...,"mode":"audio"|"video"}` -> the options that
  really exist for that link, best first, with sizes. Video options also carry
  `mute` (a copy without sound is possible), `size_mute` and `mb_mute`.
- `POST {"action":"download","url":...,"mode":"audio"|"video","option":"a-high","mute":false}`
  -> the file, streamed from the source. With `"mute":true` on a video the
  audio track is left out: the video-only stream is sent as it is, or the track
  is stripped from a muxed one with a stream copy (no re-encode).

Responses are streamed with no `Content-Length` on purpose: Vercel caps a
buffered function response at 4.5 MB but not a streamed one, so videos above
that size still work. ffmpeg (from `imageio-ffmpeg`) merges the separate video
and audio streams YouTube serves above 360p, and makes the MP3 option.

DRM services (Spotify, Apple Music, Tidal, Deezer, Anghami) are refused by
design; the same track is taken from SoundCloud/YouTube instead, in either mode.
