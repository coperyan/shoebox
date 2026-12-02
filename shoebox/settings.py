"""Application settings.

Key goals:
- No import-time side effects (no filesystem reads/dir creation at import).
- Allow config path override via env var.
- Provide a cached settings accessor for the rest of the codebase.

Environment variables:
- SHOEBOX_CONFIG_PATH: path to app.yaml (defaults to configs/app.yaml)
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator


def _gs_uri_or_none(value: str | None, message: str, *, require_object: bool = False) -> str | None:
    """Validate a ``gs://bucket[/object]`` setting.

    Only GCS is supported; a local override is what exports_dir is for. Caught
    at settings load so a typo fails at startup, not as a mangled local path.
    ``None``/empty mean "unset". With ``require_object`` the URI must name an
    object inside the bucket, not just the bucket.
    """
    if value in (None, ""):
        return None
    rest = value[len("gs://") :] if value.startswith("gs://") else ""
    bucket, _, name = rest.partition("/")
    if not bucket or (require_object and not name.strip("/")):
        raise ValueError(message)
    return value


class GCPSettings(BaseModel):
    project_id: str
    # Path to a service-account json file. Prefer ADC/Secret Manager in production.
    service_account_json: str


class BigQuerySettings(BaseModel):
    checklist_dataset: str
    ebay_dataset: str
    images_dataset: str


class eBaySettings(BaseModel):
    application: str
    user: str
    header: str
    path: str
    campaign_id: str
    # Trading API (Auth'n'Auth) token file, {"token": "..."}. Only read when a
    # pipeline actually uses the Trading client.
    trading_token_path: str = "configs/ebay_legacy.json"


class GCSSettings(BaseModel):
    image_bucket: str
    metadata_bucket: str
    ebay_bucket: str
    image_log_bucket: str


class PathSettings(BaseModel):
    data_dir: str
    query_dir: str
    exports_dir: str
    scans_dir: str
    set_images_dir: str
    tools_dir: str

    # Scan filename convention used to resolve a bare image number/id to a file
    # under scans_dir: f"{scan_prefix}{number.zfill(scan_number_padding)}{scan_extension}".
    # Defaults reproduce the historical "SCAN_0123.jpg" layout. Point these at
    # whatever your scanner/camera emits (e.g. prefix "IMG", padding 5,
    # extension ".png" -> "IMG00123.png").
    scan_prefix: str = "SCAN_"
    scan_number_padding: int = 4
    scan_extension: str = ".jpg"

    # Saved-search definitions (gitignored; template configs/searches.example.yml).
    # A file, not a directory -- deliberately absent from ensure_dirs().
    searches_file: str = "configs/searches.yaml"

    # When true, watch-searches runs `git pull --ff-only` in the directory
    # containing searches_file before loading it. Point searches_file at a
    # clone of a private repo and edits made anywhere (e.g. GitHub mobile)
    # take effect on the next run. Requires searches_file to live inside a
    # git clone with a configured upstream and non-interactive auth.
    searches_git_pull: bool = False

    # Where watch-searches keeps its seen-caches, run state, lock and hits
    # buffer. Unset (the default) means <exports_dir>/jsonl/searches/ on local
    # disk. A gs://bucket/prefix URI keeps them in GCS instead, which is what
    # lets the watcher run as a Cloud Run job: each execution starts on an
    # empty filesystem. Every host whose app.yaml names the same URI shares one
    # state and one lock -- see docs/content/guides/deployment.mdx.
    searches_state_uri: str | None = None

    # The listing queue as a GCS object: gs://bucket/prefix/listing_queue_enriched.jsonl.
    # Set it on the Cloud Run API (which writes it) and on the workstation (so
    # create-listings reads the phone's queue). Unset keeps the local file
    # <exports_dir>/jsonl/listing_queue_enriched.jsonl. See docs/content/guides/api.mdx.
    queue_uri: str | None = None

    @field_validator("searches_state_uri")
    @classmethod
    def _state_uri_is_gs(cls, value: str | None) -> str | None:
        return _gs_uri_or_none(value, "searches_state_uri must look like gs://bucket/prefix")

    @field_validator("queue_uri")
    @classmethod
    def _queue_uri_is_gs_object(cls, value: str | None) -> str | None:
        return _gs_uri_or_none(
            value,
            "queue_uri must look like gs://bucket/prefix/listing_queue_enriched.jsonl",
            require_object=True,
        )

    def ensure_dirs(self) -> None:
        Path(self.data_dir).mkdir(parents=True, exist_ok=True)
        Path(self.exports_dir).mkdir(parents=True, exist_ok=True)
        Path(self.scans_dir).mkdir(parents=True, exist_ok=True)
        Path(self.query_dir).mkdir(parents=True, exist_ok=True)
        Path(self.set_images_dir).mkdir(parents=True, exist_ok=True)
        Path(self.tools_dir).mkdir(parents=True, exist_ok=True)


class SlackSettings(BaseModel):
    bot_token: str
    app_token: str
    notify_channel: str
    pricing_channel: str
    command_channel: str
    # Saved-search hits. Optional so existing configs keep validating; falls
    # back to notify_channel when unset.
    search_channel: str = ""
    # send-offers prompts. Optional; falls back to pricing_channel when unset.
    offers_channel: str = ""
    # eBay purchase to-dos (notify-purchases), posted by the Shoebox Commands
    # app, which must be invited to it. Optional; falls back to notify_channel.
    purchases_channel: str = ""
    # Slack user IDs allowed to run commands in command_channel.
    # Empty list = anyone in the channel may run commands.
    # Also the only users who see buttons on the Slack Commands app's Home tab
    # (api/slack_home.py), which fails closed: empty = nobody.
    allowed_user_ids: list[str] = []


class GoogleCalendarSettings(BaseModel):
    calendar_id: str


class StorePolicySettings(BaseModel):
    """eBay business policy IDs (Account → Business policies)."""

    payment_policy_id: str = "REPLACE_PAYMENT_POLICY_ID"
    return_policy_id: str = "REPLACE_RETURN_POLICY_ID"
    # Single-card listings pick a fulfillment policy by price:
    fulfillment_policy_id_low: str = "REPLACE_FULFILLMENT_POLICY_ID_LOW"  # <= low_max_price
    fulfillment_policy_id_high: str = "REPLACE_FULFILLMENT_POLICY_ID_HIGH"  # above it
    # "You Pick" / multi-variation listings use their own (e.g. free-shipping) policy:
    fulfillment_policy_id_variation: str = "REPLACE_FULFILLMENT_POLICY_ID_VARIATION"


class StoreAdCampaignSettings(BaseModel):
    """Promoted-listings campaign IDs and simple routing rules.

    Resolution order in ``utils.ad_campaign.get_ad_campaign``:
    by_sport → by_set → current-year default → default.
    """

    default: str = "REPLACE_CAMPAIGN_ID"
    # If a set name starts with this year string, use ``current_year_default``.
    current_year: str | None = None
    current_year_default: str | None = None
    # Route by sport, e.g. {"Basketball": "1587...", "Football": "1587..."}.
    by_sport: dict[str, str] = Field(default_factory=dict)
    # Exact-match overrides keyed by set name, e.g. {"2025 Topps Chrome": "1587..."}.
    by_set: dict[str, str] = Field(default_factory=dict)


class StoreSettings(BaseModel):
    """Store-specific identity and eBay account values used when building
    listings. All fields have placeholder defaults so an existing config
    without a ``store`` section still validates; set real values before
    creating live listings."""

    # Public store name shown in the listing description footer.
    name: str = "Your Store"
    # eBay inventory location key (Account → Business info → Locations).
    merchant_location_key: str = "REPLACE_MERCHANT_LOCATION_KEY"
    # eBay leaf category ID (261328 = Sports Trading Cards → Singles).
    category_id: str = "261328"
    # Item condition enum for single-card listings.
    condition: str = "USED_VERY_GOOD"
    # Item condition descriptor
    condition_descriptor: str = "NEAR_MINT_OR_BETTER"
    # Message attached to seller-initiated best offers (negotiation API).
    offer_message: str = "Enjoy the discount on this card! Valid for the next 24 hours. Thank you!"
    # Price threshold separating the low/high fulfillment policies.
    fulfillment_low_max_price: float = 19.99
    policies: StorePolicySettings = Field(default_factory=StorePolicySettings)
    ad_campaigns: StoreAdCampaignSettings = Field(default_factory=StoreAdCampaignSettings)


class TcdbSettings(BaseModel):
    """Trading Card Database (tcdb.com) browser automation.

    All fields default, so an existing config without a ``tcdb`` section still
    validates.
    """

    # Persistent Chrome profile: keeps the Cloudflare clearance and the TCDB
    # login cookie between runs. Lives under data/ (gitignored) by default.
    profile_dir: str = "data/tcdb_chrome_profile"
    # Seconds to wait for you to log in by hand before giving up.
    login_timeout_s: int = 300
    # Field defaults applied to every advanced search unless overridden on the
    # command line or with `set field=value` in the session. Keys are the
    # AdvancedSearchQuery field names: category, year, set_name, set_type,
    # card_number, name, team, note.
    search_defaults: dict[str, str] = Field(default_factory=dict)


class OneDriveSettings(BaseModel):
    """Card scans fetched from OneDrive (Microsoft Graph) when they are not on
    local disk -- how the Cloud Run ``create-listings`` job started from the
    iOS app reaches ``SCAN_0234.jpg``. All fields default, so an existing
    config without an ``onedrive`` section still validates; ``enabled`` is
    false until ``client_id`` and ``scans_folder`` are set. See docs/content/guides/api.mdx.
    """

    # Application (client) ID of the Azure app registration (public client,
    # "Personal Microsoft accounts", device-code flow). No secret needed.
    client_id: str = ""
    # "consumers" for a personal Microsoft account; a tenant ID for work/school.
    authority: str = "https://login.microsoftonline.com/consumers"
    # Folder under the OneDrive root that holds the scans, e.g. "Pictures/Card Scans".
    scans_folder: str = ""
    # Delegated Graph scopes; offline_access is added by MSAL. Files.ReadWrite
    # (not just Files.Read) so the job can move a listed scan into
    # ``listed_subfolder``; changing scopes means `onedrive_login.py --login --reset`.
    scopes: list[str] = Field(default_factory=lambda: ["Files.ReadWrite"])
    # Subfolder of scans_folder a scan is moved into once it has been fetched
    # from OneDrive and uploaded -- the cloud counterpart of the workstation
    # deleting the local original, so the scans folder only holds unlisted
    # cards. Empty leaves scans where they are.
    listed_subfolder: str = "Listed"
    # MSAL token cache. The local file is written by scripts/onedrive_login.py;
    # the gs:// object (written by --upload, then kept fresh by the job) is used
    # whenever it is set, and is what Cloud Run needs: refresh tokens rotate,
    # so the cache must be writable, which a mounted secret is not.
    token_cache_path: str = "configs/onedrive_token_cache.json"
    token_cache_uri: str | None = None

    @field_validator("token_cache_uri")
    @classmethod
    def _token_cache_uri_is_gs_object(cls, value: str | None) -> str | None:
        return _gs_uri_or_none(
            value,
            "onedrive.token_cache_uri must look like gs://bucket/prefix/onedrive_token_cache.json",
            require_object=True,
        )

    @property
    def enabled(self) -> bool:
        return bool(self.client_id and self.scans_folder)


_ONEDRIVE_BAD_CHARS = set('\\:*?"<>|')
ONEDRIVE_FOLDER_MAX_LEN = 400


def normalize_onedrive_folder(value: str) -> str:
    """A folder path under the OneDrive root, as typed in the iOS app:
    ``" /Pictures/Card Scans/ "`` -> ``"Pictures/Card Scans"``.

    The job moves listed scans out of this folder, so it must stay a plain
    relative path: ValueError for an empty path, ``.`` / ``..`` segments,
    backslashes, control characters, or a character OneDrive rejects in a name
    (``:`` would also end the ``root:/path:`` segment of a Graph URL).
    """
    parts = [part.strip() for part in str(value).strip().split("/")]
    parts = [part for part in parts if part]
    if not parts:
        raise ValueError("the OneDrive folder is empty")
    for part in parts:
        if part in (".", ".."):
            raise ValueError("the OneDrive folder must not contain '.' or '..'")
        if any(ch in _ONEDRIVE_BAD_CHARS or ord(ch) < 32 for ch in part):
            raise ValueError(
                'the OneDrive folder must not contain \\ : * ? " < > | or control characters'
            )
    folder = "/".join(parts)
    if len(folder) > ONEDRIVE_FOLDER_MAX_LEN:
        raise ValueError(f"the OneDrive folder is longer than {ONEDRIVE_FOLDER_MAX_LEN} characters")
    return folder


def with_scans_folder(settings: Settings, folder: str) -> Settings:
    """A copy of ``settings`` reading scans from ``folder`` instead of
    ``onedrive.scans_folder`` (one app-requested run)."""
    onedrive = settings.onedrive.model_copy(
        update={"scans_folder": normalize_onedrive_folder(folder)}
    )
    return settings.model_copy(update={"onedrive": onedrive})


class CloudRunSettings(BaseModel):
    """Where the API finds the Cloud Run job it starts for app-triggered
    listing runs (``POST /queue/listings``). Project is ``gcp.project_id``."""

    region: str = "us-central1"
    listings_job: str = "create-listings"


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    gcp: GCPSettings
    bigquery: BigQuerySettings
    gcs: GCSSettings
    paths: PathSettings
    ebay: eBaySettings
    slack: SlackSettings
    google_calendar: GoogleCalendarSettings
    store: StoreSettings = Field(default_factory=StoreSettings)
    tcdb: TcdbSettings = Field(default_factory=TcdbSettings)
    onedrive: OneDriveSettings = Field(default_factory=OneDriveSettings)
    cloud_run: CloudRunSettings = Field(default_factory=CloudRunSettings)


def _resolve_config_path(config_path: str | os.PathLike[str] | None = None) -> Path:
    if config_path is None:
        config_path = os.getenv("SHOEBOX_CONFIG_PATH", "configs/app.yaml")
    return Path(config_path)


@lru_cache(maxsize=1)
def get_settings(config_path: str | os.PathLike[str] | None = None) -> Settings:
    """Load and validate settings from YAML.

    This function is cached (singleton-like) but *does not* create directories.
    Call `ensure_runtime_dirs()` explicitly from entrypoints.
    """

    path = _resolve_config_path(config_path)
    if not path.exists():
        raise FileNotFoundError(
            f"Missing config file: {path}. "
            "Create it from configs/app.example.yml (or set SHOEBOX_CONFIG_PATH)."
        )

    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    return Settings(**raw)


def ensure_runtime_dirs(config_path: str | os.PathLike[str] | None = None) -> None:
    """Create local directories referenced by settings."""

    settings = get_settings(config_path)
    settings.paths.ensure_dirs()
