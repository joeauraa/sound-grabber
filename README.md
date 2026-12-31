# sound-grabber

Paste a link, pick audio or video and a quality, get the file.

One WSGI app in `api/audio.py` (stdlib + yt-dlp + ffmpeg):

- `POST {"action":"formats","url":...}` -> the audio/video options that really
  exist for that link, best first, with sizes.
- `POST {"action":"download","url":...,"mode":"audio"|"video","option":"a-high"}`
  -> the file, streamed from the source.

Responses are streamed with no `Content-Length` on purpose: Vercel caps a
buffered function response at 4.5 MB but not a streamed one, so videos above
that size still work. ffmpeg (from `imageio-ffmpeg`) merges the separate video
and audio streams YouTube serves above 360p, and makes the MP3 option.

DRM services (Spotify, Apple Music, Tidal, Deezer, Anghami) are refused by
design; the same track is taken from SoundCloud/YouTube instead.
