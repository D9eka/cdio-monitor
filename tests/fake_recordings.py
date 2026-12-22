"""Фейковые серверы записей: BBB (metadata.xml, видео, слайды) и Контур.Толк (JSON записи, видео)."""

import httpx

BBB = "bbb-claster.urfu.ru"
TOLK = "urfucom.ktalk.ru"
RID = "dd0ccf06a92802f2e34b45452a6eb373847897b7-1789197476929"
RID2 = "5a9abf1c48c38923f8cda20e96d349f1321e7083-1757990257637"
PRES = "presentation/" + RID2 + "/svgs"

METADATA = """<?xml version="1.0"?>
<recording><id>{rid}</id><state>published</state><published>{published}</published>
<start_time>1789197476929</start_time><end_time>1789202411940</end_time><participants>54</participants>
<meeting id="{rid}" externalId="x" name="Практики системной инженерии 2025" breakout="false"/></recording>"""

SHAPES = f"""<svg>
<image id="image1" class="slide" in="0.0" out="14.2" xlink:href="{PRES}/slide1.svg" text="{PRES[:-5]}/textfiles/slide-1.txt"/>
<image id="image2" class="slide" in="14.2" out="35.7" xlink:href="{PRES}/slide2.svg" text="{PRES[:-5]}/textfiles/slide-2.txt"/>
<image id="image3" class="slide" in="35.7" out="50.0" xlink:href="{PRES}/slide1.svg" text="{PRES[:-5]}/textfiles/slide-1.txt"/>
<image id="image4" class="slide" in="50.0" out="60.0" xlink:href="presentation/deskshare.png"/>
</svg>"""


class FakeRecordings:
    def __init__(self):
        self.published = {RID: "true"}
        self.full_video = True  # есть ли video-0.m4v
        self.downloads: list[str] = []
        self.tolk = {
            "XnKvD9clQu6lgqKi7ses": {
                "id": "XnKvD9clQu6lgqKi7ses",
                "title": "Запись Цифровые технологии управления предприятием (Сидоров С.С. СБ 10:15)",
                "createdDate": "2026-09-05T05:15:02.614Z",
                "duration": 11354,
                "status": "complete",
                "qualities": [
                    {"status": "complete", "fileUrl": "/recording-blob/XnKvD9clQu6lgqKi7ses/240p", "size": {"height": 240}},
                    {"status": "complete", "fileUrl": "/recording-blob/XnKvD9clQu6lgqKi7ses/900p", "size": {"height": 900}},
                ],
                "transcription": {"transcriptionUrl": "https://speechcore.kontur.host/records/abc", "status": "complete"},
            }
        }

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        if host == BBB:
            return self._bbb(request, path)
        if host == TOLK:
            return self._tolk(request, path)
        return httpx.Response(404)

    def _file(self, request, body: bytes, mime: str) -> httpx.Response:
        headers = {"content-type": mime, "content-length": str(len(body))}
        if request.method == "HEAD":
            return httpx.Response(200, headers=headers)
        self.downloads.append(request.url.path)
        return httpx.Response(200, headers=headers, content=body)

    def _bbb(self, request, path):
        for rid, published in self.published.items():
            if path == f"/presentation/{rid}/metadata.xml":
                return httpx.Response(200, text=METADATA.format(rid=rid, published=published))
            if path == f"/playback/video/{rid}/video-0.m4v" and self.full_video:
                return self._file(request, b"FULL VIDEO", "video/x-m4v")
            if path == f"/presentation/{rid}/video/webcams.mp4":
                return self._file(request, b"WEBCAMS", "video/mp4")
            if path == f"/presentation/{rid}/shapes.svg":
                return httpx.Response(200, text=SHAPES)
            if path.startswith(f"/presentation/{rid}/presentation/"):
                if path.endswith("slide-1.txt"):
                    # Текст слайда читается вместе с shapes.svg при каждой проверке: это не скачивание файла
                    return httpx.Response(200, headers={"content-type": "text/plain"}, text="V-модель\nТребования")
                if path.endswith(".svg"):
                    return self._file(request, b"<svg/>", "image/svg+xml")
        # nginx на отсутствующий файл отвечает HTML-страницей 404
        return httpx.Response(404, headers={"content-type": "text/html"}, text="<html>404</html>")

    def _tolk(self, request, path):
        if path.startswith("/api/recordings/"):
            key = path.rsplit("/", 1)[1]
            data = self.tolk.get(key)
            return httpx.Response(200, json=data) if data else httpx.Response(403, json={"error": "forbidden"})
        if path.startswith("/recording-blob/"):
            body = b"TOLK " + path.rsplit("/", 1)[1].encode()
            if request.headers.get("range") == "bytes=0-0":
                return httpx.Response(206, headers={"content-range": f"bytes 0-0/{len(body)}"}, content=body[:1])
            self.downloads.append(path)
            return httpx.Response(200, headers={"content-type": "video/mp4"}, content=body)
        return httpx.Response(404)
