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


def download(url, quality):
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


def main():
    job = cb("get_job").get("job")
    if not job:
        print("job not found")
        return
    args = job.get("args") or {}
    try:
        report("running", progress="מתחיל הורדה מיוטיוב...")
        path, title = download(args["url"], args.get("quality", "720"))
        drive = Drive(job.get("drive_token"))
        folder = drive.folder("DRIV_Temp" if args.get("temp") else "My_Downloads")
        file_id, name = drive.upload(path, folder)
        report("done", data={"results": [{"name": name, "ok": True, "fileId": file_id}]})
        print("done")
    except yt_dlp.utils.DownloadError as e:
        msg = str(e)
        if "Sign in" in msg or "bot" in msg:
            msg = "יוטיוב חסם את השרת (בקשת אימות). אפשר להוסיף קובץ cookies - ראה הוראות."
        elif "Private" in msg or "unavailable" in msg:
            msg = "הסרטון פרטי או לא זמין"
        report("error", data=msg[:300])
        print("error DownloadError")
    except Exception as e:
        report("error", data=(str(e) or type(e).__name__)[:300])
        print("error", type(e).__name__)


if __name__ == "__main__":
    main()
