"""Google Drive endpoints used by the source-scoped student library adapter."""

import asyncio
import re
from urllib.parse import quote

_TOKEN = re.compile(r"[A-Za-z0-9_-]{6,160}\Z")
_FIELDS = (
    "id,name,mimeType,parents,trashed,size,version,md5Checksum,sha256Checksum,"
    "permissions(type,role,deleted),capabilities(canDownload),copyRequiresWriterPermission"
)


class StudyDriveClientMixin:
    def _study_url(self, file_id):
        from google_client import GoogleError

        if not self.study_drive_ready:
            raise GoogleError("missing_scopes")
        if not isinstance(file_id, str) or not _TOKEN.fullmatch(file_id):
            raise GoogleError("invalid_input")
        return "https://www.googleapis.com/drive/v3/files/" + quote(file_id, safe="")

    async def study_drive_metadata(self, file_id):
        from google_client import GoogleError

        url = self._study_url(file_id)
        data = await self._request("GET", url, params={"fields": _FIELDS, "supportsAllDrives": "true"})
        if not self.study_drive_ready or not isinstance(data, dict) or data.get("id") != file_id:
            raise GoogleError("malformed_response")
        return data

    async def study_drive_bytes(self, file_id, maximum):
        from google_client import GoogleError

        url = self._study_url(file_id)
        if type(maximum) is not int or not 0 < maximum <= 8 * 1024 * 1024:
            raise GoogleError("invalid_input")
        try:
            async with asyncio.timeout(35), self._attachment_slot, self._slots:
                self._check()
                await self._refresh()
                self._study_url(file_id)
                headers = {
                    "Accept": "application/octet-stream",
                    "Accept-Encoding": "identity",
                    "Authorization": "Bearer " + self._token,
                }
                async with self._http.stream(
                    "GET", url, params={"alt": "media", "supportsAllDrives": "true"}, headers=headers
                ) as response:
                    if (
                        response.status_code != 200
                        or response.headers.get("Content-Encoding", "identity") != "identity"
                    ):
                        raise GoogleError("unavailable")
                    declared = response.headers.get("Content-Length")
                    if declared is not None and (
                        not re.fullmatch(r"[0-9]{1,10}", declared) or int(declared) > maximum
                    ):
                        raise GoogleError("response_too_large")
                    body = bytearray()
                    async for block in response.aiter_bytes(65536):
                        if len(body) + len(block) > maximum:
                            raise GoogleError("response_too_large")
                        body.extend(block)
                    self._study_url(file_id)
                    return bytes(body)
        except TimeoutError:
            raise GoogleError("request_timeout") from None
