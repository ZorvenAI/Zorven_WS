# spike-audio-clock: #665 audio-clock measurement

A throwaway harness: not deployed, not in CI. The findings and decision are in
[`docs/spikes/O-09-audio-clock-note.md`](../docs/spikes/O-09-audio-clock-note.md).

It plays a scripted WAV through Chromium's fake capture device into a page
that copies the production recorder. The page sends the audio over a
WebSocket to the real `GoogleSTTAdapter` and Google STT v2, and the harness
logs every clock along the way.

| File | Does |
|---|---|
| `make_script.py` | Builds the scripted WAV ("marker N" every 4 s, two macOS voices) with measured true onsets |
| `page.html` | Recorder copy (getUserMedia, MediaRecorder 20 ms, arrayBuffer→send) plus an AudioWorklet energy-onset clock |
| `server.py` | Serves the page, feeds chunks in arrival order to `GoogleSTTAdapter`, logs arrivals and finals, saves the WebM |
| `drive.mjs` | Launches Chromium with the WAV as the microphone (uses the frontend's Playwright) |
| `run_all.sh` | One 13-min run at `stream_limit_s=280` and N 4-min runs at 30 s |
| `analyze.py` | Per-marker comparison of the audio clock, chunk counter, arrival time and Google `t_start` |
| `clusters.py` | Walks the WebM EBML structure: where the Clusters are, and their timecodes |
| `experiments/join_alignment.py` | Chunk-boundary vs Cluster-aligned stream joins, scored against one control stream |
| `channels.html` | D-2: multi-channel check for a real interface, run by hand |
| `results/` | The reports the note quotes. Raw audio and runs go to `out/` (ignored) |

Needs Application Default Credentials for `zorven-503517`
(`gcloud auth application-default login`), `ffmpeg`, macOS `say`, and
`google-cloud-speech` in the repo's `.venv`.
