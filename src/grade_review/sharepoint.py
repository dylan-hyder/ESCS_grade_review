"""Minimal SharePoint client: Microsoft Graph for lists/files, SharePoint REST for attachments.

Graph cannot read list-item attachments (where instructors attach the CAR), so
those two calls go to the SharePoint REST API using the same sign-in.
"""

from __future__ import annotations

import os
import time
from urllib.parse import quote, urlparse

import msal
import requests

from .config import Config


class GraphError(RuntimeError):
    pass


class SharePointClient:
    def __init__(self, cfg: Config):
        sp = cfg.sharepoint
        if not sp.configured:
            raise GraphError(
                "SharePoint is not configured in config.toml ([sharepoint] tenant_id, client_id, "
                "site_hostname, site_path). Use `sync --csv` / `rollup` until it is."
            )
        self.sp = sp
        self.base = sp.graph_base.rstrip("/")
        self.site_url = f"https://{sp.site_hostname}/{sp.site_path.strip('/')}"
        graph_resource = "{0.scheme}://{0.netloc}".format(urlparse(self.base))
        authority = f"{sp.authority_host.rstrip('/')}/{sp.tenant_id}"
        self._http = requests.Session()
        self._site_id: str | None = None
        self._list_ids: dict[str, str] = {}
        self._drive_ids: dict[str, str] = {}

        if sp.auth_mode == "app":
            secret = os.environ.get("GRADE_REVIEW_CLIENT_SECRET")
            if not secret:
                raise GraphError("auth_mode='app' needs the GRADE_REVIEW_CLIENT_SECRET environment variable.")
            self._app = msal.ConfidentialClientApplication(sp.client_id, client_credential=secret, authority=authority)
            self._graph_scopes = [f"{graph_resource}/.default"]
            self._sp_scopes = None  # SharePoint REST app-only requires a certificate, not a secret
        else:
            cfg.data_dir.mkdir(parents=True, exist_ok=True)
            self._cache_file = cfg.data_dir / "msal_cache.json"
            self._cache = msal.SerializableTokenCache()
            if self._cache_file.exists():
                self._cache.deserialize(self._cache_file.read_text(encoding="utf-8"))
            self._app = msal.PublicClientApplication(sp.client_id, authority=authority, token_cache=self._cache)
            self._graph_scopes = [f"{graph_resource}/Sites.Manage.All"]
            self._sp_scopes = [f"https://{sp.site_hostname}/AllSites.Read"]

    # ---- auth --------------------------------------------------------------
    def _token(self, scopes: list[str]) -> str:
        if isinstance(self._app, msal.ConfidentialClientApplication):
            result = self._app.acquire_token_for_client(scopes=scopes)
        else:
            result = None
            accounts = self._app.get_accounts()
            if accounts:
                result = self._app.acquire_token_silent(scopes, account=accounts[0])
            if not result:
                flow = self._app.initiate_device_flow(scopes=scopes)
                if "user_code" not in flow:
                    raise GraphError(f"Could not start Microsoft sign-in: {flow}")
                print(flow["message"])  # "To sign in, use a web browser to open ... and enter the code ..."
                result = self._app.acquire_token_by_device_flow(flow)
            if self._cache.has_state_changed:
                self._cache_file.write_text(self._cache.serialize(), encoding="utf-8")
        if "access_token" not in result:
            raise GraphError(f"Microsoft sign-in failed: {result.get('error_description', result)}")
        return result["access_token"]

    def _send(self, method: str, url: str, scopes: list[str], raw: bool = False, **kwargs):
        extra_headers = kwargs.pop("headers", {})
        for attempt in range(5):
            headers = {"Authorization": f"Bearer {self._token(scopes)}", **extra_headers}
            r = self._http.request(method, url, headers=headers, timeout=120, **kwargs)
            if r.status_code in (429, 503) and attempt < 4:
                time.sleep(int(r.headers.get("Retry-After", 2 ** attempt)))
                continue
            if not r.ok:
                raise GraphError(f"{method} {url} -> HTTP {r.status_code}: {r.text[:500]}")
            if raw:
                return r.content
            return r.json() if r.content else {}
        raise GraphError(f"{method} {url}: gave up after retries")

    def request(self, method: str, path: str, **kwargs) -> dict:
        url = path if path.startswith("http") else self.base + path
        return self._send(method, url, self._graph_scopes, **kwargs)

    # ---- site / lists ------------------------------------------------------
    @property
    def site_id(self) -> str:
        if not self._site_id:
            path = "/" + self.sp.site_path.strip("/")
            self._site_id = self.request("GET", f"/sites/{self.sp.site_hostname}:{path}")["id"]
        return self._site_id

    def find_list(self, name: str) -> str | None:
        if name in self._list_ids:
            return self._list_ids[name]
        data = self.request("GET", f"/sites/{self.site_id}/lists", params={"$select": "id,displayName"})
        for lst in data.get("value", []):
            if lst["displayName"].lower() == name.lower():
                self._list_ids[name] = lst["id"]
                return lst["id"]
        return None

    def create_list(self, name: str, columns: list[dict], template: str = "genericList") -> str:
        body = {"displayName": name, "list": {"template": template}}
        if columns:
            body["columns"] = columns
        list_id = self.request("POST", f"/sites/{self.site_id}/lists", json=body)["id"]
        self._list_ids[name] = list_id
        return list_id

    def column_names(self, list_id: str) -> set[str]:
        data = self.request("GET", f"/sites/{self.site_id}/lists/{list_id}/columns", params={"$select": "name"})
        return {c["name"] for c in data.get("value", [])}

    def add_column(self, list_id: str, column: dict) -> None:
        self.request("POST", f"/sites/{self.site_id}/lists/{list_id}/columns", json=column)

    def list_items(self, list_id: str) -> list[dict]:
        """All items as {'id': ..., 'fields': {...}}."""
        items: list[dict] = []
        url = f"/sites/{self.site_id}/lists/{list_id}/items?expand=fields&$top=500"
        while url:
            data = self.request("GET", url)
            items.extend({"id": i["id"], "fields": i.get("fields", {})} for i in data.get("value", []))
            url = data.get("@odata.nextLink")
        return items

    def get_item(self, list_id: str, item_id: str) -> dict:
        i = self.request("GET", f"/sites/{self.site_id}/lists/{list_id}/items/{item_id}?expand=fields")
        return {"id": i["id"], "fields": i.get("fields", {})}

    def create_item(self, list_id: str, fields: dict) -> str:
        return self.request("POST", f"/sites/{self.site_id}/lists/{list_id}/items", json={"fields": fields})["id"]

    def update_item(self, list_id: str, item_id: str, fields: dict) -> None:
        self.request("PATCH", f"/sites/{self.site_id}/lists/{list_id}/items/{item_id}/fields", json=fields)

    # ---- attachments (SharePoint REST) ------------------------------------
    def _sp_rest(self, path: str, raw: bool = False):
        if self._sp_scopes is None:
            raise GraphError("Reading list attachments needs auth_mode = 'device' (app-only SharePoint REST requires a certificate).")
        return self._send("GET", f"{self.site_url}/_api/{path}", self._sp_scopes, raw=raw,
                          headers={"Accept": "application/json;odata=nometadata"})

    def attachments(self, list_id: str, item_id: str) -> list[dict]:
        """[{'FileName': ..., 'ServerRelativeUrl': ...}] for a list item."""
        data = self._sp_rest(f"web/lists(guid'{list_id}')/items({int(item_id)})/AttachmentFiles")
        return data.get("value", [])

    def download_attachment(self, server_relative_url: str) -> bytes:
        quoted = quote(server_relative_url.replace("'", "''"))
        return self._sp_rest(f"web/GetFileByServerRelativeUrl('{quoted}')/$value", raw=True)

    # ---- document library (Graph) -----------------------------------------
    def ensure_library(self, name: str) -> str:
        """Drive id for a document library, creating the library if needed."""
        if name in self._drive_ids:
            return self._drive_ids[name]
        list_id = self.find_list(name) or self.create_list(name, [], template="documentLibrary")
        drive_id = self.request("GET", f"/sites/{self.site_id}/lists/{list_id}/drive")["id"]
        self._drive_ids[name] = drive_id
        return drive_id

    def upload(self, drive_id: str, path: str, content: bytes, content_type: str) -> str:
        """Upload (or overwrite; the library keeps version history) a file < 4 MB; returns its web URL."""
        encoded = quote(path.strip("/"))
        item = self.request("PUT", f"/drives/{drive_id}/root:/{encoded}:/content",
                            data=content, headers={"Content-Type": content_type})
        return item["webUrl"]
