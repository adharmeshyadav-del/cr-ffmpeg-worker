import os
os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import urllib.request
from huggingface_hub import HfApi


def make_obfuscated_id(key: str, salt: str) -> str:
    return hashlib.sha256(f"{salt}{key}".encode("utf-8")).hexdigest()[:16]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input-dir", required=True)
    ap.add_argument("--raw-file", required=True)
    ap.add_argument("--job-id", required=True)
    ap.add_argument("--obf-key", required=True)
    ap.add_argument("--hf-bucket", required=True)
    ap.add_argument("--hf-key-salt", default="mewtv_hf_")
    ap.add_argument("--qualities", default="1080p,480p")
    ap.add_argument("--with-mp4", default="false")
    ap.add_argument("--callback-url", default="")
    ap.add_argument("--worker-token", default="")
    args = ap.parse_args()

    hf_token = os.environ.get("HF_TOKEN", "").strip()
    if not hf_token:
        raise RuntimeError("HF_TOKEN secret is missing on GitHub Actions runner")

    obf_id = make_obfuscated_id(args.obf_key, args.hf_key_salt)
    base_url = f"https://huggingface.co/buckets/{args.hf_bucket}/resolve/media/{obf_id}"
    stage = f"/tmp/hf_stage_{obf_id}"
    os.makedirs(stage, exist_ok=True)

    try:
        # 1. Extract English (or first) subtitle from raw source as .ass & .vtt
        probe = json.loads(subprocess.check_output([
            "ffprobe", "-v", "error",
            "-show_entries", "stream=index,codec_type:stream_tags=language",
            "-of", "json", args.raw_file
        ], text=True))
        subs = [s for s in probe.get("streams", []) if s.get("codec_type") == "subtitle"]
        eng_sub = next((s for s in subs if str(s.get("tags", {}).get("language", "")).lower() in ("eng", "en")), subs[0] if subs else None)

        vtt_url = None
        ass_url = None
        if eng_sub:
            idx = eng_sub["index"]
            try:
                subprocess.run(["ffmpeg", "-y", "-i", args.raw_file, "-map", f"0:{idx}", os.path.join(stage, "s_en.ass")], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                ass_url = f"{base_url}/s_en.ass"
            except Exception:
                pass
            try:
                subprocess.run(["ffmpeg", "-y", "-i", args.raw_file, "-map", f"0:{idx}", "-c:s", "webvtt", os.path.join(stage, "s_en.vtt")], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                vtt_url = f"{base_url}/s_en.vtt"
            except Exception:
                pass

        # 2. Slice each encoded quality (.mp4) into 4s .bin HLS chunks
        a_sub_m4a = os.path.join(args.input_dir, "a_sub.m4a")
        a_dub_m4a = os.path.join(args.input_dir, "a_dub.m4a")
        has_dual_audio = os.path.exists(a_sub_m4a) and os.path.exists(a_dub_m4a)

        def slice_audio(src_m4a, prefix_name):
            am3u8 = os.path.join(stage, f"{prefix_name}.m3u8")
            subprocess.run([
                "ffmpeg", "-y", "-i", src_m4a, "-c:a", "copy",
                "-hls_time", "4", "-hls_playlist_type", "vod",
                "-hls_flags", "independent_segments",
                "-hls_segment_filename", os.path.join(stage, f"{prefix_name}_%04d.bin"),
                am3u8
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            with open(am3u8, "r", encoding="utf-8") as f:
                alines = f.read().splitlines()
            with open(am3u8, "w", encoding="utf-8") as f:
                f.write("\n".join(f"{base_url}/{ln.strip()}" if (ln and not ln.startswith("#")) else ln for ln in alines) + "\n")

        if has_dual_audio:
            slice_audio(a_sub_m4a, "a_sub")
            slice_audio(a_dub_m4a, "a_dub")

        master_lines = ["#EXTM3U", "#EXT-X-VERSION:6"]
        dub_master_lines = ["#EXTM3U", "#EXT-X-VERSION:6"]
        if vtt_url:
            with open(os.path.join(stage, "s_en.m3u8"), "w", encoding="utf-8") as f:
                f.write(f"#EXTM3U\n#EXT-X-TARGETDURATION:1800\n#EXT-X-VERSION:3\n#EXT-X-MEDIA-SEQUENCE:0\n#EXT-X-PLAYLIST-TYPE:VOD\n#EXTINF:1800.0,\n{vtt_url}\n#EXT-X-ENDLIST\n")
            sub_tag = f'#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English",DEFAULT=YES,AUTOSELECT=YES,LANGUAGE="en",URI="{base_url}/s_en.m3u8"'
            master_lines.append(sub_tag)
            dub_master_lines.append(sub_tag)
        if has_dual_audio:
            master_lines.append(f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="Japanese",DEFAULT=YES,AUTOSELECT=YES,LANGUAGE="jpn",URI="{base_url}/a_sub.m3u8"')
            master_lines.append(f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="English",DEFAULT=NO,AUTOSELECT=YES,LANGUAGE="eng",URI="{base_url}/a_dub.m3u8"')
            dub_master_lines.append(f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="English",DEFAULT=YES,AUTOSELECT=YES,LANGUAGE="eng",URI="{base_url}/a_dub.m3u8"')
            dub_master_lines.append(f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="Japanese",DEFAULT=NO,AUTOSELECT=YES,LANGUAGE="jpn",URI="{base_url}/a_sub.m3u8"')

        bw_map = {"1080p": (4500000, "1920x1080"), "480p": (1200000, "854x480")}
        uploaded_qualities = []
        for q in [x.strip() for x in args.qualities.split(",") if x.strip()]:
            q_mp4 = os.path.join(args.input_dir, f"{q}.mp4")
            if not os.path.exists(q_mp4):
                continue
            q_m3u8 = os.path.join(stage, f"v_{q}.m3u8")
            subprocess.run([
                "ffmpeg", "-y", "-i", q_mp4,
                "-c:v", "copy", "-c:a", "copy",
                "-hls_time", "4", "-hls_playlist_type", "vod",
                "-hls_flags", "independent_segments",
                "-hls_segment_filename", os.path.join(stage, f"c_{q}_%04d.bin"),
                q_m3u8
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            with open(q_m3u8, "r", encoding="utf-8") as f:
                lines = f.read().splitlines()
            rewritten = [f"{base_url}/{ln.strip()}" if (ln and not ln.startswith("#")) else ln for ln in lines]
            with open(q_m3u8, "w", encoding="utf-8") as f:
                f.write("\n".join(rewritten) + "\n")

            bw, res = bw_map.get(q, (2500000, "1280x720"))
            sub_attr = ',SUBTITLES="subs"' if vtt_url else ""
            aud_attr = ',AUDIO="aud"' if has_dual_audio else ""
            master_lines.append(f"#EXT-X-STREAM-INF:BANDWIDTH={bw},RESOLUTION={res}{aud_attr}{sub_attr}")
            master_lines.append(f"{base_url}/v_{q}.m3u8")
            if has_dual_audio:
                dub_master_lines.append(f"#EXT-X-STREAM-INF:BANDWIDTH={bw},RESOLUTION={res}{aud_attr}{sub_attr}")
                dub_master_lines.append(f"{base_url}/v_{q}.m3u8")
            uploaded_qualities.append(q)

        with open(os.path.join(stage, "m.m3u8"), "w", encoding="utf-8") as f:
            f.write("\n".join(master_lines) + "\n")
        dub_master_url = None
        if has_dual_audio:
            with open(os.path.join(stage, "m_dub.m3u8"), "w", encoding="utf-8") as f:
                f.write("\n".join(dub_master_lines) + "\n")
            dub_master_url = f"{base_url}/m_dub.m3u8"

        mp4_url = None
        if args.with_mp4.lower() == "true":
            top_mp4 = os.path.join(args.input_dir, "1080p.mp4")
            if os.path.exists(top_mp4):
                dl_name = f"d_{obf_id[:8]}.mp4"
                shutil.copy2(top_mp4, os.path.join(stage, dl_name))
                mp4_url = f"{base_url}/{dl_name}?download=true"

        api = HfApi(token=hf_token)
        api.sync_bucket(source=stage, dest=f"hf://buckets/{args.hf_bucket}/media/{obf_id}", token=hf_token)

        result = {
            "ok": True,
            "job_id": args.job_id,
            "obf_id": obf_id,
            "qualities": uploaded_qualities,
            "master_url": f"{base_url}/m.m3u8",
            "dub_master_url": dub_master_url,
            "vtt_url": vtt_url,
            "ass_url": ass_url,
            "download_mp4_url": mp4_url,
        }
        print(json.dumps(result, indent=2))

        if args.callback_url:
            req = urllib.request.Request(
                args.callback_url,
                data=json.dumps(result).encode("utf-8"),
                headers={"Content-Type": "application/json", "x-worker-token": args.worker_token, "User-Agent": "HF-Worker/1.0"},
                method="POST",
            )
            urllib.request.urlopen(req, timeout=20).read()
    finally:
        shutil.rmtree(stage, ignore_errors=True)


if __name__ == "__main__":
    main()
