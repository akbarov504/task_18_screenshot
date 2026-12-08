import os
import time
import logging
import tempfile
import requests
from PIL import Image
import io
import subprocess
from datetime import datetime, timezone

TOKEN_URL = "http://127.0.0.1:8787/token"
DEVICE_INFO_URL = "http://127.0.0.1:8787/info"
UPLOAD_URL_ENDPOINT = "https://dev-gw.tracksafe365.com/services/glsstream/api/google-cloud-storage/upload-url"
NOTIFY_ENDPOINT = "https://dev-gw.tracksafe365.com/services/glsstream/api/screenshots"

SCREENSHOT_TYPE = "screenshot"

CAMERA_TYPE = "all"
INTERVAL = 60
SCREENSHOT_FORMAT = "p1080"
WEBP_QUALITY = 80

FORMAT_MAP = {
    "p1080": {"label": "P1080", "scale": "1920:1080"},
    "p720": {"label": "P720", "scale": "1280:720"},
    "p480": {"label": "P480", "scale": "854:480"},
    "p144": {"label": "P144", "scale": "256:144"},
}

CAMERA_STREAMS = {
    "in": {
        "api_type": "INSIDE",
        "virtual_device": "/dev/video43",   # IN_VIRTUAL_VIDEO_DEVICE_2
        "virtual_size": "1280x720",
        "real_device": "/dev/v4l/by-path/platform-xhci-hcd.0.auto-usb-0:1.3:1.0-video-index0",
        "real_size": "1920x1080",
        "real_input_format": "mjpeg",
        "real_pixel_format": None,
    },
    "out": {
        "api_type": "OUTSIDE",
        "virtual_device": "/dev/video42",   # OUT_VIRTUAL_VIDEO_DEVICE_2
        "virtual_size": "1280x720",
        "real_device": "/dev/v4l/by-path/platform-rkisp-vir1-video-index0",
        "real_size": "1920x1080",
        "real_input_format": None,
        "real_pixel_format": "nv12",
    },
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("screenshot_app")

def get_token_info() -> dict:
    resp = requests.get(TOKEN_URL, timeout=5)
    resp.raise_for_status()
    token = resp.json().get("token")
    if not token:
        raise RuntimeError("/token javobida token topilmadi")

    resp = requests.get(DEVICE_INFO_URL, headers=auth_headers(token), timeout=10)
    resp.raise_for_status()
    truck_id = resp.json().get("truckId")
    if truck_id is None:
        raise RuntimeError(f"/info javobida truckId topilmadi: {resp.text}")

    return {"token": token, "truck_id": str(truck_id)}

def auth_headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}

def _ffmpeg_input_args(cam: dict) -> list:
    if os.path.exists(cam["virtual_device"]):
        return ["-f", "v4l2", "-video_size", cam["virtual_size"],
                "-i", cam["virtual_device"]]

    if not os.path.exists(cam["real_device"]):
        raise RuntimeError(
            f"kamera topilmadi: {cam['virtual_device']} ham, {cam['real_device']} ham yo'q"
        )

    args = ["-f", "v4l2"]
    if cam["real_input_format"]:
        args += ["-input_format", cam["real_input_format"]]
    if cam["real_pixel_format"]:
        args += ["-pixel_format", cam["real_pixel_format"]]
    args += ["-video_size", cam["real_size"], "-i", cam["real_device"]]
    return args

def capture_screenshot(cam: dict, scale: str) -> bytes:
    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
        tmp_path = tmp.name

    try:
        cmd = [
            "ffmpeg", "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
            *_ffmpeg_input_args(cam),
            "-frames:v", "1",
            "-vf", f"scale={scale}",
            "-q:v", "2",
            tmp_path,
        ]
        proc = subprocess.run(cmd, capture_output=True, timeout=15)
        if proc.returncode != 0:
            raise RuntimeError(f"ffmpeg xato: {proc.stderr.decode(errors='ignore')}")

        # ffmpeg'da libwebp yo'q: JPEG olib, Pillow bilan WebP'ga o'giramiz
        with Image.open(tmp_path) as img:
            buf = io.BytesIO()
            img.save(buf, format="WEBP", quality=WEBP_QUALITY)

        image_bytes = buf.getvalue()
        if not image_bytes:
            raise RuntimeError("WebP bo'sh fayl qaytardi")

        return image_bytes
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass

def get_upload_url(file_name: str, token: str) -> str:
    resp = requests.post(
        UPLOAD_URL_ENDPOINT,
        json={"fileName": file_name},
        headers=auth_headers(token),
        timeout=10,
    )
    resp.raise_for_status()
    data = resp.json()

    url = data.get("url")
    if not url:
        raise RuntimeError(f"upload-url javobida url topilmadi: {data}")
    return url

def upload_to_gcs(upload_url: str, image_bytes: bytes) -> None:
    resp = requests.put(
        upload_url,
        data=image_bytes,
        headers={"Content-Type": "image/webp"},
        timeout=30,
    )
    resp.raise_for_status()

def notify_backend(
    token: str,
    global_screenshot_id: str,
    camera_api_type: str,
    device_datetime: str,
    fmt_label: str,
    screenshot_key: str,
    filesize: int,
) -> None:
    body = {
        "globalScreenshotId": global_screenshot_id,
        "cameraType": camera_api_type,
        "deviceDateTime": device_datetime,
        "format": fmt_label,
        "screenshotKey": screenshot_key,
        "filesize": filesize,
    }
    resp = requests.post(
        NOTIFY_ENDPOINT,
        json=body,
        headers=auth_headers(token),
        timeout=10,
    )
    resp.raise_for_status()

def process_one_camera(camera_key: str, truck_id: str, token: str, fmt_key: str) -> None:
    cam = CAMERA_STREAMS[camera_key]
    fmt = FORMAT_MAP[fmt_key]

    now = datetime.now(timezone.utc)
    date_folder = now.strftime("%Y-%m-%d")
    time_suffix = now.strftime("%H%M%S%f")[:-3]
    device_datetime = now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"

    global_screenshot_id = f"{truck_id}_{now.strftime('%Y-%m-%d_%H-%M-%S')}"

    ext = "webp"
    screenshot_key = (
        f"safety/{SCREENSHOT_TYPE}/{camera_key.lower()}/{truck_id}/"
        f"{date_folder}/{global_screenshot_id}{time_suffix}.{ext}"
    )

    log.info("[%s] screenshot olinmoqda...", camera_key)
    image_bytes = capture_screenshot(cam, fmt["scale"])
    filesize = len(image_bytes)

    log.info("[%s] upload-url so'ralmoqda...", camera_key)
    upload_url = get_upload_url(screenshot_key, token)

    log.info("[%s] GCS'ga yuklanmoqda (%d bayt)...", camera_key, filesize)
    upload_to_gcs(upload_url, image_bytes)

    log.info("[%s] backendga notify qilinmoqda...", camera_key)
    notify_backend(
        token=token,
        global_screenshot_id=global_screenshot_id,
        camera_api_type=cam["api_type"],
        device_datetime=device_datetime,
        fmt_label=fmt["label"],
        screenshot_key=screenshot_key,
        filesize=filesize,
    )
    log.info("[%s] tayyor: %s", camera_key, screenshot_key)

def run_cycle(camera_type: str, fmt_key: str) -> None:
    token_info = get_token_info()
    token = token_info["token"]
    truck_id = token_info["truck_id"]

    if camera_type == "all":
        cameras = ["in", "out"]
    elif camera_type in ("in", "out"):
        cameras = [camera_type]
    else:
        raise ValueError(f"Noto'g'ri camera_type: {camera_type}")

    for cam_key in cameras:
        try:
            process_one_camera(cam_key, truck_id, token, fmt_key)
        except Exception:
            log.exception("[%s] xatolik yuz berdi", cam_key)

def main():
    log.info(
        "Screenshot app ishga tushdi: camera_type=%s interval=%ss format=%s",
        CAMERA_TYPE, INTERVAL, SCREENSHOT_FORMAT,
    )
    while True:
        start = time.monotonic()
        run_cycle(CAMERA_TYPE, SCREENSHOT_FORMAT)
        elapsed = time.monotonic() - start
        sleep_for = max(0, INTERVAL - elapsed)
        time.sleep(sleep_for)

if __name__ == "__main__":
    main()
