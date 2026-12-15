# -*- coding: utf-8 -*-
"""
הורדה מיוטיוב עם yt-dlp (מתעדכן אוטומטית לגרסה האחרונה בכל הרצה) והעלאה לדרייב.
רץ ב-GitHub Actions, מקבל את המשימה מה-Worker לפי JOB_ID.
args: url, quality (360/480/720/1080/audio), temp (True = תיקייה זמנית להורדה למחשב)
"""
import glob
import os
import time

import requests
import yt_dlp

WORKER = os.environ["WORKER_URL"].rstrip("/")
SECRET = os.environ["CALLBACK_SECRET"]
JOB_ID = os.environ["JOB_ID"]
CHUNK = 8 * 1024 * 1024


def cb(op, payload=None):
    r = requests.post(f"{WORKER}/tg-callback", json={"op": op, "job_id": JOB_ID, **(payload or {})},
                      headers={"X-Callback-Secret": SECRET}, timeout=60)
    r.raise_for_status()
    return r.json()


def report(status, data=None, progress=None):
    try:
        cb("report", {"status": status, "data": data, "progress": progress})
    except Exception as e:
        print("report failed:", type(e).__name__)


_last = [0]


def hook(d):
    if d.get("status") == "downloading" and time.time() - _last[0] > 5:
        _last[0] = time.time()
        total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
        pct = int(d.get("downloaded_bytes", 0) * 100 / total) if total else 0
        report("running", progress=f"מוריד מיוטיוב... {pct}%")


BLOCK_WORDS = ("not available", "isn't available", "Sign in", "bot", "429", "HTTP Error 403")
WARP_PROXY = "socks5://127.0.0.1:40000"


def download(url, quality):
    """מנסה ישירות; אם יוטיוב חוסם את השרת - מנסה שוב דרך Cloudflare WARP (כתובת אחרת)."""
    attempts = [None, {"player_client": ["tv", "web_safari", "mweb"]}]
    if os.environ.get("WARP_OK") == "1":
        attempts += [("proxy", None), ("proxy", {"player_client": ["tv", "web_safari", "mweb"]})]
    last = None
    for a in attempts:
        proxy = WARP_PROXY if isinstance(a, tuple) else None
        ex = a[1] if isinstance(a, tuple) else a
        try:
            for f in glob.glob("out/*"):
                os.remove(f)
            return _download(url, quality, proxy, ex)
        except yt_dlp.utils.DownloadError as e:
            last = e
            if not any(w in str(e) for w in BLOCK_WORDS):
                raise
            print("blocked, retrying another way")
            report("running", progress="יוטיוב חסם - מנסה בדרך אחרת...")
    raise last


def _download(url, quality, proxy, extractor):
    os.makedirs("out", exist_ok=True)
    if quality == "audio":
        fmt = "bestaudio[ext=m4a]/bestaudio/best"
    else:
        h = int(quality)
        fmt = (f"bestvideo[height<={h}][ext=mp4]+bestaudio[ext=m4a]/"
               f"best[height<={h}][ext=mp4]/best[height<={h}]/best")
    opts = {
        "format": fmt,
        "merge_output_format": "mp4",
        "outtmpl": "out/%(title).150B.%(ext)s",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "progress_hooks": [hook],
        "retries": 5,
    }
    if os.path.exists("cookies.txt"):
        opts["cookiefile"] = "cookies.txt"
    if proxy:
        opts["proxy"] = proxy
    if extractor:
        opts["extractor_args"] = {"youtube": extractor}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    files = sorted(glob.glob("out/*"), key=os.path.getsize, reverse=True)
    if not files:
        raise RuntimeError("ההורדה לא יצרה קובץ")
    return files[0], info.get("title") or "video"


class Drive:
    def __init__(self, token):
        self.s = requests.Session()
        self.s.headers["Authorization"] = f"Bearer {token}"

    def folder(self, name):
        q = f"name='{name}' and mimeType='application/vnd.google-apps.folder' and trashed=false"
        r = self.s.get("https://www.googleapis.com/drive/v3/files", params={"q": q})
        r.raise_for_status()
        f = r.json().get("files", [])
        if f:
            return f[0]["id"]
        r = self.s.post("https://www.googleapis.com/drive/v3/files",
                        json={"name": name, "mimeType": "application/vnd.google-apps.folder"})
        r.raise_for_status()
        return r.json()["id"]

    def upload(self, path, folder_id):
        size = os.path.getsize(path)
        name = os.path.basename(path)
        mime = "audio/mp4" if name.endswith(".m4a") else "video/mp4" if name.endswith(".mp4") else "application/octet-stream"
        r = self.s.post("https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable",
                        json={"name": name, "parents": [folder_id]},
                        headers={"X-Upload-Content-Type": mime, "X-Upload-Content-Length": str(size)})
        if r.status_code == 401:
            raise RuntimeError("פג תוקף ההתחברות לגוגל - התחבר מחדש באתר ונסה שוב")
        r.raise_for_status()
        url = r.headers["Location"]
        sent = 0
        with open(path, "rb") as fh:
            while True:
                data = fh.read(CHUNK)
                if not data:
                    break
                end = sent + len(data) - 1
                for attempt in range(6):
                    try:
                        rr = self.s.put(url, data=data, headers={"Content-Range": f"bytes {sent}-{end}/{size}"}, timeout=300)
                        if rr.status_code in (200, 201, 308):
                            break
                    except requests.RequestException:
                        pass
                    time.sleep(2 ** attempt)
                else:
                    raise RuntimeError("העלאה לדרייב נכשלה")
                sent += len(data)
                report("running", progress=f"מעלה לדרייב... {sent * 100 // size}%")
        if rr.status_code not in (200, 201):
            raise RuntimeError("דרייב לא אישר את סיום ההעלאה")
        return rr.json()["id"], name


DIRECT_CHUNK = 20 * 1024 * 1024
DIRECT_MAX = 500 * 1024 * 1024


def send_direct(path):
    size = os.path.getsize(path)
    if size > DIRECT_MAX:
        raise RuntimeError(f"הקובץ גדול מדי להורדה ישירה ({size // 1048576}MB). בחר איכות נמוכה יותר או 'שמור בדרייב'.")
    name = os.path.basename(path)
    n = 0
    with open(path, "rb") as fh:
        while True:
            data = fh.read(DIRECT_CHUNK)
            if not data:
                break
            for attempt in range(5):
                try:
                    r = requests.post(f"{WORKER}/tg-callback", params={"op": "chunk", "job_id": JOB_ID, "n": n},
                                      data=data, headers={"X-Callback-Secret": SECRET}, timeout=300)
                    if r.ok:
                        break
                except requests.RequestException:
                    pass
                time.sleep(2 ** attempt)
            else:
                raise RuntimeError("שליחת הקובץ לשרת נכשלה")
            n += 1
            report("running", progress=f"מכין להורדה... {min(100, n * DIRECT_CHUNK * 100 // size)}%")
    mime = "audio/mp4" if name.endswith(".m4a") else "video/mp4" if name.endswith(".mp4") else "application/octet-stream"
    return {"direct": True, "name": name, "size": size, "chunks": n, "mime": mime}


def main():
    job = cb("get_job").get("job")
    if not job:
        print("job not found")
        return
    args = job.get("args") or {}
    try:
        report("running", progress="מתחיל הורדה מיוטיוב...")
        path, title = download(args["url"], args.get("quality", "720"))
        if args.get("direct"):
            report("done", data=send_direct(path))
        else:
            drive = Drive(job.get("drive_token"))
            file_id, name = drive.upload(path, drive.folder("My_Downloads"))
            report("done", data={"results": [{"name": name, "ok": True, "fileId": file_id}]})
        print("done")
    except yt_dlp.utils.DownloadError as e:
        msg = str(e)
        if any(w in msg for w in BLOCK_WORDS):
            msg = "יוטיוב חוסם כרגע את שרת ההורדה. נסה שוב בעוד כמה דקות; אם זה חוזר - צריך להוסיף cookies (YT_COOKIES)."
        elif "Private" in msg:
            msg = "הסרטון פרטי"
        report("error", data=msg[:300])
        print("error DownloadError")
    except Exception as e:
        report("error", data=(str(e) or type(e).__name__)[:300])
        print("error", type(e).__name__)


if __name__ == "__main__":
    main()
