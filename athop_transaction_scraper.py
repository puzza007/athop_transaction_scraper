#!/usr/bin/env python

import logging
import os
import statistics
import shutil
import sqlite3
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, Dict, Generator, List, NamedTuple, Optional, Set, Tuple
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.common.exceptions import (
    NoSuchElementException,
    TimeoutException,
    WebDriverException,
)
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from gtfs import GtfsStore, Journey, encode_polyline, simplify_path

# Set timezone to Pacific/Auckland
AUCKLAND_TZ = ZoneInfo("Pacific/Auckland")
os.environ["TZ"] = "Pacific/Auckland"

# Configure logging with Auckland timezone
logging.Formatter.converter = lambda *args: datetime.now(AUCKLAND_TZ).timetuple()
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger("athop")


def google_maps_place_url(lat: float, lon: float) -> str:
    """Google Maps link to a single point."""
    return f"https://www.google.com/maps/search/?api=1&query={lat},{lon}"


def google_maps_transit_url(
    origin: Tuple[float, float], destination: Tuple[float, float]
) -> str:
    """Google Maps transit directions link between two points."""
    return (
        "https://www.google.com/maps/dir/?api=1"
        f"&origin={origin[0]},{origin[1]}"
        f"&destination={destination[0]},{destination[1]}"
        "&travelmode=transit"
    )


SLACK_IMAGE_URL_MAX_LEN = 3000


def mapbox_journey_image_url(
    token: str, journey: Journey, style: str = "mapbox/streets-v12"
) -> str:
    """Mapbox Static Images URL showing a journey's path between two stops.

    Slack rejects image URLs over 3000 characters, so long shapes are
    progressively simplified until the URL fits.
    """
    path = journey.path
    tolerance = 0.00005
    while True:
        overlays = ",".join(
            [
                f"path-4+1d4ed8-0.8({quote(encode_polyline(path), safe='')})",
                f"pin-s-a+2563eb({journey.origin[1]},{journey.origin[0]})",
                f"pin-s-b+dc2626({journey.destination[1]},{journey.destination[0]})",
            ]
        )
        url = (
            f"https://api.mapbox.com/styles/v1/{style}/static/{overlays}/auto/600x400@2x"
            f"?padding=60&access_token={token}"
        )
        if len(url) <= SLACK_IMAGE_URL_MAX_LEN or len(path) <= 2:
            return url
        tolerance *= 2
        path = simplify_path(journey.path, tolerance)
        if len(path) > 2 and len(path) == len(journey.path):
            # Simplification is not converging; fall back to a straight line
            path = [journey.origin, journey.destination]


class Transaction(NamedTuple):
    """Structured transaction data."""

    card_id: str
    card_name: Optional[str]
    cardtransactionid: str
    description: str
    location: str
    transactiondatetime: str
    hop_balance_display: str
    value: Optional[float]
    value_display: str
    journey_id: str
    refundrequested: int
    refundable_value: float
    transaction_type_description: str
    transaction_type: str


class TripStats(NamedTuple):
    """Trip duration statistics."""

    current_mins: float
    avg_mins: Optional[float]
    stddev_mins: Optional[float]
    sample_count: int


class Config:
    """Configuration management with validation."""

    def __init__(self) -> None:
        self.username = self._get_required("AT_USERNAME")
        self.password = self._get_required("AT_PASSWORD")
        self.cards = self._parse_cards(self._get_required("AT_CARDS"))
        self.database_file = self._get_required("AT_DATABASE_FILE")
        self.period = self._get_int_env("AT_PERIOD", 3600)
        self.startup_delay = self._get_int_env("AT_STARTUP_DELAY", 60)
        self.slack_token = os.getenv("AT_SLACK_API_TOKEN")
        self.slack_channel = os.getenv("AT_SLACK_CHANNEL")
        self.max_retries = self._get_int_env("AT_MAX_RETRIES", 3)
        self.request_timeout = self._get_int_env("AT_REQUEST_TIMEOUT", 30)
        self.gtfs_url = os.getenv("AT_GTFS_URL", "https://gtfs.at.govt.nz/gtfs.zip")
        # 0 disables GTFS stop lookups (and map links) entirely
        self.gtfs_refresh_days = self._get_int_env("AT_GTFS_REFRESH_DAYS", 7)
        # Rebuildable GTFS cache; lives next to the main database by default
        self.gtfs_database_file = os.getenv(
            "AT_GTFS_DATABASE_FILE",
            os.path.join(os.path.dirname(self.database_file), "gtfs.db"),
        )
        # Optional: public Mapbox token for static journey map images
        self.mapbox_token = os.getenv("AT_MAPBOX_TOKEN")
        self.mapbox_style = os.getenv("AT_MAPBOX_STYLE", "mapbox/streets-v12")

    @staticmethod
    def _get_required(key: str) -> str:
        value = os.getenv(key)
        if not value:
            logger.error(f"Required environment variable {key} is not set")
            sys.exit(1)
        return value

    @staticmethod
    def _get_int_env(key: str, default: int) -> int:
        """Get integer environment variable with validation."""
        value_str = os.getenv(key, str(default))
        try:
            return int(value_str)
        except ValueError:
            logger.error(f"Invalid {key} value: {value_str!r} (must be an integer)")
            sys.exit(1)

    @staticmethod
    def _parse_cards(cards_str: str) -> Dict[str, Optional[str]]:
        """Parse cards string into dict of card_id: card_name.

        Supports format "card_id" or "card_id:card_name"
        Example: "7824670200018019639:Paul,7824670200008525496:Family"
        """
        cards: Dict[str, Optional[str]] = {}
        for card_entry in cards_str.split(","):
            card_entry = card_entry.strip()
            if ":" in card_entry:
                card_id, card_name = card_entry.split(":", 1)
                cards[card_id.strip()] = card_name.strip()
            else:
                cards[card_entry] = None
        return cards


class ATHopScraper:
    """Main scraper class with improved error handling and structure."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.session: Optional[requests.Session] = None
        self.gtfs = GtfsStore(config.gtfs_database_file)
        self.gtfs_enabled = config.gtfs_refresh_days > 0
        self.slack_client: Optional[WebClient] = None
        self._init_slack()

    def _init_slack(self) -> None:
        """Initialize Slack client if credentials provided."""
        if self.config.slack_token and self.config.slack_channel:
            self.slack_client = WebClient(token=self.config.slack_token)
            logger.info(
                f"Slack client initialized for channel {self.config.slack_channel}"
            )
        else:
            logger.info("Slack notifications disabled (missing token or channel)")

    def _create_session(self) -> requests.Session:
        """Create requests session with retry strategy."""
        session = requests.Session()
        retry_strategy = Retry(
            total=self.config.max_retries,
            backoff_factor=1,
            status_forcelist=[429, 500, 502, 503, 504],
        )
        adapter = HTTPAdapter(max_retries=retry_strategy)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        # Note: timeout should be set per-request, not on session
        return session

    def _create_chrome_options(self) -> Options:
        """Create Chrome options for headless mode."""
        options = Options()
        for arg in [
            "--headless",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--window-size=1920,1080",
            "--disable-blink-features=AutomationControlled",
        ]:
            options.add_argument(arg)

        # Set binary location for Chromium (used on ARM64/Linux)
        chromium_path = shutil.which("chromium") or shutil.which("chromium-browser")
        if chromium_path:
            options.binary_location = chromium_path

        return options

    def login(self) -> bool:
        """Perform login using Selenium to handle Azure AD B2C authentication."""
        chrome_options = self._create_chrome_options()
        driver = None

        try:
            logger.info("Starting headless browser for authentication...")

            # Create Chrome driver with optional explicit chromedriver path
            chromedriver_path = shutil.which("chromedriver")
            if chromedriver_path:
                service = Service(executable_path=chromedriver_path)
                driver = webdriver.Chrome(service=service, options=chrome_options)  # type: ignore[call-arg]
            else:
                driver = webdriver.Chrome(options=chrome_options)

            # Navigate to login page
            logger.info("Navigating to login page...")
            driver.get("https://at.govt.nz/account/SignIn/MyATAuth")

            # Wait for the Azure AD B2C login form to load
            wait = WebDriverWait(driver, 20)

            # Wait for email field to be clickable
            logger.info("Waiting for login form...")
            email_field = wait.until(EC.element_to_be_clickable((By.ID, "signInName")))

            # Enter credentials
            logger.info("Entering credentials...")
            email_field.send_keys(self.config.username)

            # Wait for password field to be clickable
            password_field = wait.until(EC.element_to_be_clickable((By.ID, "password")))
            password_field.send_keys(self.config.password)

            # Wait for sign in button to be clickable
            sign_in_button = wait.until(EC.element_to_be_clickable((By.ID, "next")))
            sign_in_button.click()

            # Wait for authentication to complete - the page might show a "Continue" button or auto-submit
            logger.info("Waiting for authentication to complete...")
            time.sleep(3)  # Give time for the form to process

            # Check if we're still on the federation page (might need to click Continue)
            if "federation.aucklandtransport.govt.nz" in driver.current_url:
                logger.info("Still on federation page, looking for continue button...")
                try:
                    # Look for any submit button that continues the flow
                    continue_button = wait.until(
                        EC.element_to_be_clickable(
                            (
                                By.CSS_SELECTOR,
                                "button[type='submit'], input[type='submit']",
                            )
                        )
                    )
                    continue_button.click()
                    time.sleep(2)
                except (TimeoutException, NoSuchElementException) as e:
                    logger.info(
                        f"No continue button found: {e}, page might auto-submit"
                    )

            # Now wait for the redirect to at.govt.nz (with longer timeout as it involves OIDC flow)
            wait_long = WebDriverWait(driver, 30)
            wait_long.until(
                EC.url_contains("at.govt.nz"),
                message="Timeout waiting for redirect to at.govt.nz after login",
            )

            logger.info(
                f"Successfully authenticated! Current URL: {driver.current_url}"
            )

            # Transfer cookies from Selenium to requests session
            self.session = self._create_session()

            selenium_cookies = driver.get_cookies()
            for cookie in selenium_cookies:
                self.session.cookies.set(
                    cookie["name"], cookie["value"], domain=cookie.get("domain")
                )

            logger.info(
                f"Transferred {len(selenium_cookies)} cookies to requests session"
            )
            logger.info("Login successful")
            return True

        except TimeoutException as e:
            logger.error(f"Timeout during login: {e}")
            if driver:
                try:
                    screenshot_path = "/tmp/login_error.png"
                    driver.save_screenshot(screenshot_path)
                    logger.error(f"Screenshot saved to {screenshot_path}")
                except WebDriverException as e:
                    logger.debug(f"Failed to save screenshot: {e}")
            return False
        except WebDriverException as e:
            logger.error(f"Login failed: {e}")
            if driver:
                try:
                    driver.save_screenshot("/tmp/login_error.png")
                except WebDriverException as e:
                    logger.debug(f"Failed to save screenshot: {e}")
            return False
        finally:
            if driver:
                driver.quit()

    @contextmanager
    def database_connection(self) -> Generator[sqlite3.Connection, None, None]:
        """Context manager for database connections."""
        conn = None
        try:
            conn = sqlite3.connect(self.config.database_file)
            yield conn
            conn.commit()
        except sqlite3.Error as e:
            logger.error(f"Database error: {e}")
            if conn:
                conn.rollback()
            raise
        finally:
            if conn:
                conn.close()

    def ensure_database(self) -> None:
        """Initialize database schema from file or embedded schema."""
        with self.database_connection() as conn:
            # Check if table exists
            res = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='transactions'"
            ).fetchone()

            if res is not None:
                # Ensure tap_mismatch_notifications exists and has the new schema
                cols = {
                    row[1]
                    for row in conn.execute(
                        "PRAGMA table_info(tap_mismatch_notifications)"
                    ).fetchall()
                }
                if not cols:
                    # Table doesn't exist yet, create it
                    conn.executescript(
                        """
                        CREATE TABLE IF NOT EXISTS tap_mismatch_notifications (
                            card_id TEXT,
                            journey_id TEXT,
                            mismatch_type TEXT,
                            notified_at TEXT,
                            PRIMARY KEY (card_id, journey_id)
                        );
                        """
                    )
                    logger.info("Created tap_mismatch_notifications table")
                elif "transaction_id" in cols:
                    # Migrate from old schema
                    conn.executescript(
                        """
                        DROP TABLE tap_mismatch_notifications;
                        CREATE TABLE tap_mismatch_notifications (
                            card_id TEXT,
                            journey_id TEXT,
                            mismatch_type TEXT,
                            notified_at TEXT,
                            PRIMARY KEY (card_id, journey_id)
                        );
                        """
                    )
                    logger.info("Migrated tap_mismatch_notifications table")
                return

            # Try to load schema from file first
            schema_file = os.path.join(os.path.dirname(__file__), "schema.sql")
            if os.path.exists(schema_file):
                with open(schema_file, "r") as f:
                    schema = f.read()
                # executescript can handle multiple statements
                conn.executescript(schema)
            else:
                # Fallback to embedded schema
                schema = """
                CREATE TABLE IF NOT EXISTS transactions (
                    card_id TEXT,
                    card_name TEXT,
                    cardtransactionid TEXT,
                    description TEXT,
                    location TEXT,
                    transactiondatetime TEXT,
                    hop_balance_display TEXT,
                    value REAL,
                    value_display TEXT,
                    journey_id TEXT,
                    refundrequested INTEGER,
                    refundable_value REAL,
                    transaction_type_description TEXT,
                    transaction_type TEXT,
                    PRIMARY KEY (card_id, cardtransactionid)
                );

                CREATE TABLE IF NOT EXISTS tap_mismatch_notifications (
                    card_id TEXT,
                    journey_id TEXT,
                    mismatch_type TEXT,
                    notified_at TEXT,
                    PRIMARY KEY (card_id, journey_id)
                );
                """
                conn.executescript(schema)
            logger.info("Database initialized")

    def refresh_gtfs(self) -> None:
        """Download the AT GTFS feed into the local cache if it is stale."""
        if not self.gtfs_enabled:
            return
        try:
            if self.gtfs.is_stale(timedelta(days=self.config.gtfs_refresh_days)):
                self.gtfs.refresh(self.config.gtfs_url, datetime.now(AUCKLAND_TZ))
        except Exception as e:
            # GTFS is an enhancement; never let it block scraping
            logger.exception(f"GTFS refresh failed: {e}")

    def fetch_transactions(self, card_id: str) -> Optional[List[Dict[str, Any]]]:
        """Fetch transactions for a single card."""
        if not self.session:
            logger.error("No active session")
            return None

        try:
            response = self.session.get(
                f"https://at.govt.nz/hop/cards/{card_id}/transactions",
                timeout=self.config.request_timeout,
            )
            response.raise_for_status()

            data = response.json()
            return data.get("Transactions", [])

        except requests.HTTPError as e:
            logger.error(f"HTTP error fetching card {card_id}: {e}")
        except requests.exceptions.JSONDecodeError:
            logger.error(f"Invalid JSON response for card {card_id}")
        except requests.RequestException as e:
            logger.error(f"Request error for card {card_id}: {e}")

        return None

    def process_transaction(
        self, card_id: str, card_name: Optional[str], transaction: Dict[str, Any]
    ) -> Optional[Transaction]:
        """Process a single transaction into Transaction object."""
        try:
            # Skip pending transactions
            if transaction.get("description") == "TRANSACTION(S) PENDING":
                logger.debug(f"Skipping pending transaction for card {card_id}")
                return None

            return Transaction(
                card_id=card_id,
                card_name=card_name,
                cardtransactionid=transaction["cardtransactionid"],
                description=transaction["description"],
                location=transaction["location"],
                transactiondatetime=transaction["transactiondatetime"],
                hop_balance_display=transaction["hop-balance-display"],
                value=transaction.get("value"),
                value_display=transaction["value-display"],
                journey_id=str(transaction["journey-id"]),
                refundrequested=transaction["refundrequested"],
                refundable_value=transaction["refundable-value"],
                transaction_type_description=transaction[
                    "transaction-type-description"
                ],
                transaction_type=transaction["transaction-type"],
            )
        except KeyError as e:
            logger.error(f"Missing required field in transaction: {e}")
            return None

    @staticmethod
    def _parse_duration_mins(start_iso: str, end_iso: str) -> Optional[float]:
        """Parse ISO 8601 timestamps and return duration in minutes."""
        try:
            start = datetime.fromisoformat(start_iso)
            end = datetime.fromisoformat(end_iso)
            mins = (end - start).total_seconds() / 60
            return mins if mins > 0 else None
        except ValueError:
            return None

    @staticmethod
    def _get_journey_origin(
        txn: Transaction, conn: sqlite3.Connection
    ) -> Optional[Tuple[str, str]]:
        """Return (location, datetime) of the Tag on for a Tag off transaction."""
        if txn.transaction_type_description != "Tag off":
            return None

        # A journey can have several legs (transfers), so take the most
        # recent Tag on before this Tag off
        return conn.execute(
            """
            SELECT location, transactiondatetime FROM transactions
            WHERE card_id = ? AND journey_id = ? AND transaction_type_description = 'Tag on'
              AND transactiondatetime <= ?
              AND transactiondatetime NOT LIKE '0001%'
            ORDER BY transactiondatetime DESC
            LIMIT 1
            """,
            (txn.card_id, txn.journey_id, txn.transactiondatetime),
        ).fetchone()

    def _get_trip_stats(
        self, txn: Transaction, conn: sqlite3.Connection, tag_on: Tuple[str, str]
    ) -> Optional[TripStats]:
        """Get trip statistics for a Tag off transaction given its Tag on."""
        origin, tag_on_time = tag_on
        current_mins = self._parse_duration_mins(tag_on_time, txn.transactiondatetime)
        if not current_mins:
            return None

        # Find historical trips on the same route
        historical = conn.execute(
            """
            SELECT t_on.transactiondatetime, t_off.transactiondatetime
            FROM transactions t_on
            JOIN transactions t_off ON t_on.card_id = t_off.card_id
              AND t_on.journey_id = t_off.journey_id
            WHERE t_on.card_id = ?
              AND t_on.transaction_type_description = 'Tag on'
              AND t_off.transaction_type_description = 'Tag off'
              AND t_on.location = ? AND t_off.location = ?
              AND t_off.cardtransactionid != ?
              AND t_on.transactiondatetime NOT LIKE '0001%'
              AND t_off.transactiondatetime NOT LIKE '0001%'
            """,
            (txn.card_id, origin, txn.location, txn.cardtransactionid),
        ).fetchall()

        durations = [
            d
            for on_time, off_time in historical
            if (d := self._parse_duration_mins(on_time, off_time))
        ]

        if not durations:
            return TripStats(current_mins, None, None, 0)

        avg = statistics.mean(durations)
        stddev = statistics.pstdev(durations) if len(durations) >= 2 else None
        return TripStats(current_mins, avg, stddev, len(durations))

    def send_slack_notification(
        self, txn: Transaction, conn: Optional[sqlite3.Connection] = None
    ) -> None:
        """Send Slack notification for new transaction."""
        if not self.slack_client:
            return

        # Determine emoji based on transaction type
        emoji_map = {"Bus": ":bus:", "Train": ":train:", "Ferry": ":ferry:"}
        emoji = next(
            (
                emoji
                for keyword, emoji in emoji_map.items()
                if keyword in txn.description
            ),
            ":credit_card:",
        )

        # Format the card name for header
        card_display = f"{txn.card_name}'s Card" if txn.card_name else "HOP Card"

        # Format amount - use value_display if available, otherwise format value
        amount_display = (
            txn.value_display
            if txn.value_display is not None
            else (f"${txn.value:.2f}" if txn.value is not None else "N/A")
        )

        # Link the location to a map when the stop is known. GTFS lookups
        # must never break a notification, so failures just drop the link.
        location_display = txn.location
        stop = None
        if self.gtfs_enabled:
            try:
                stop = self.gtfs.lookup_stop(txn.location)
            except Exception as e:
                logger.warning(f"GTFS stop lookup failed for {txn.location!r}: {e}")
        if stop:
            location_display = f"<{google_maps_place_url(*stop)}|{txn.location}>"

        # Build rich block layout
        blocks: List[Dict[str, Any]] = [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": f"{emoji} New HOP Transaction",
                    "emoji": True,
                },
            },
            {
                "type": "section",
                "fields": [
                    {"type": "mrkdwn", "text": f"*Card:*\n{card_display}"},
                    {
                        "type": "mrkdwn",
                        "text": f"*Date/Time:*\n{txn.transactiondatetime}",
                    },
                ],
            },
            {
                "type": "section",
                "fields": [
                    {"type": "mrkdwn", "text": f"*Description:*\n{txn.description}"},
                    {"type": "mrkdwn", "text": f"*Location:*\n{location_display}"},
                ],
            },
            {
                "type": "section",
                "fields": [
                    {"type": "mrkdwn", "text": f"*Amount:*\n{amount_display}"},
                    {
                        "type": "mrkdwn",
                        "text": f"*Balance:*\n{txn.hop_balance_display}",
                    },
                ],
            },
        ]

        # Add trip stats for Tag off events (requires db connection)
        journey_origin = self._get_journey_origin(txn, conn) if conn else None
        trip_stats = (
            self._get_trip_stats(txn, conn, journey_origin)
            if conn and journey_origin
            else None
        )
        if trip_stats:
            current_mins, avg_mins, stddev_mins, sample_count = trip_stats

            # Format current trip time
            trip_time_text = f"*Trip Time:*\n{current_mins:.0f} min"

            # Format historical stats if available
            if avg_mins is not None and sample_count > 0:
                stats_text = f"*Historical ({sample_count} trips):*\n"
                stats_text += f"Avg: {avg_mins:.0f} min"
                if stddev_mins is not None:
                    stats_text += f" (±{stddev_mins:.0f})"

                # Add comparison indicator
                if stddev_mins is not None and stddev_mins > 0:
                    z_score = (current_mins - avg_mins) / stddev_mins
                    if z_score > 2:
                        trip_time_text += " :warning: (slow)"
                    elif z_score < -2:
                        trip_time_text += " :zap: (fast)"
            else:
                stats_text = "*Historical:*\nNo prior trips"

            blocks.append(
                {
                    "type": "section",
                    "fields": [
                        {"type": "mrkdwn", "text": trip_time_text},
                        {"type": "mrkdwn", "text": stats_text},
                    ],
                }
            )

        # Add the inferred route and a journey map for Tag off events:
        # a Mapbox static image if a token is configured, else a Google link
        journey = None
        if journey_origin and self.gtfs_enabled:
            try:
                journey = self.gtfs.find_journey(
                    journey_origin[0],
                    txn.location,
                    datetime.fromisoformat(journey_origin[1]),
                )
            except Exception as e:
                logger.warning(f"GTFS journey lookup failed: {e}")
        if journey and journey_origin:
            journey_label = f"{journey_origin[0]} → {txn.location}"
            if journey.route_short_name:
                route_text = f"*Route:*\n{journey.route_short_name}"
                if journey.trip_headsign:
                    route_text += f" to {journey.trip_headsign}"
                blocks.append(
                    {
                        "type": "section",
                        "fields": [{"type": "mrkdwn", "text": route_text}],
                    }
                )
                journey_label = f"{journey.route_short_name}: {journey_label}"
            if self.config.mapbox_token:
                blocks.append(
                    {
                        "type": "image",
                        "image_url": mapbox_journey_image_url(
                            self.config.mapbox_token,
                            journey,
                            self.config.mapbox_style,
                        ),
                        "alt_text": journey_label,
                        "title": {"type": "plain_text", "text": journey_label},
                    }
                )
            else:
                blocks.append(
                    {
                        "type": "section",
                        "text": {
                            "type": "mrkdwn",
                            "text": f":world_map: <{google_maps_transit_url(journey.origin, journey.destination)}|View journey on map>",
                        },
                    }
                )

        blocks.extend(
            [
                {
                    "type": "context",
                    "elements": [
                        {
                            "type": "mrkdwn",
                            "text": f"Transaction ID: {txn.cardtransactionid} | Journey: {txn.journey_id} | Type: {txn.transaction_type_description}",
                        }
                    ],
                },
                {"type": "divider"},
            ]
        )

        try:
            # Ensure slack_channel is not None before sending message
            if self.config.slack_channel is None:
                logger.error(
                    "Slack channel is not configured; cannot send notification."
                )
                return
            self.slack_client.chat_postMessage(
                channel=self.config.slack_channel,
                icon_emoji=":robot_face:",
                blocks=blocks,
                text=f"New HOP transaction: {txn.description} at {txn.location}",  # Fallback text
                unfurl_links=False,
                unfurl_media=False,
            )
        except SlackApiError as e:
            logger.error(f"Slack notification failed: {e}")

    def _check_new_transactions_for_mismatch(
        self,
        card_id: str,
        card_name: Optional[str],
        new_journey_ids: Set[str],
        conn: sqlite3.Connection,
    ) -> None:
        """Check if previous journeys are incomplete when new journeys appear.

        For each new journey_id, checks that the preceding journey (by journey_id)
        has both a tag on and tag off. If not, sends a Slack notification about the
        incomplete journey.
        """
        if not self.slack_client:
            return

        numeric_journey_ids = {jid for jid in new_journey_ids if str(jid).isdigit()}
        for journey_id in sorted(numeric_journey_ids, key=int):
            # Find the previous journey_id for this card
            cursor = conn.execute(
                """
                SELECT DISTINCT journey_id
                FROM transactions
                WHERE card_id = ?
                  AND transaction_type_description IN ('Tag on', 'Tag off')
                  AND transactiondatetime NOT LIKE '0001%'
                  AND CAST(journey_id AS INTEGER) < CAST(? AS INTEGER)
                ORDER BY CAST(journey_id AS INTEGER) DESC
                LIMIT 1
                """,
                (card_id, journey_id),
            )
            row = cursor.fetchone()
            if not row:
                continue

            prev_journey_id = row[0]

            # Check if we've already notified about this journey
            cursor = conn.execute(
                """
                SELECT 1 FROM tap_mismatch_notifications
                WHERE card_id = ? AND journey_id = ?
                """,
                (card_id, prev_journey_id),
            )
            if cursor.fetchone():
                continue

            # Get the transactions for the previous journey
            cursor = conn.execute(
                """
                SELECT transaction_type_description, transactiondatetime, location
                FROM transactions
                WHERE card_id = ? AND journey_id = ?
                  AND transaction_type_description IN ('Tag on', 'Tag off')
                ORDER BY transactiondatetime
                """,
                (card_id, prev_journey_id),
            )
            prev_txns = cursor.fetchall()
            prev_types = {t[0] for t in prev_txns}

            has_tag_on = "Tag on" in prev_types
            has_tag_off = "Tag off" in prev_types

            if has_tag_on and has_tag_off:
                continue

            if has_tag_on:
                mismatch_type = "missing_tag_off"
                missing_action = "tag off"
            else:
                mismatch_type = "missing_tag_on"
                missing_action = "tag on"

            existing_txn = prev_txns[0]

            self._send_mismatch_notification(
                card_id,
                card_name,
                prev_journey_id,
                existing_txn[0],  # transaction type
                existing_txn[1],  # datetime
                existing_txn[2],  # location
                missing_action,
            )

            conn.execute(
                """
                INSERT INTO tap_mismatch_notifications
                (card_id, journey_id, mismatch_type, notified_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    card_id,
                    prev_journey_id,
                    mismatch_type,
                    datetime.now(AUCKLAND_TZ).isoformat(),
                ),
            )
            logger.info(
                f"Sent mismatch notification for {mismatch_type} "
                f"on journey {prev_journey_id} for card {card_id}"
            )

    def _send_mismatch_notification(
        self,
        card_id: str,
        card_name: Optional[str],
        journey_id: str,
        existing_type: str,
        existing_time: str,
        existing_location: str,
        missing_action: str,
    ) -> None:
        """Send Slack notification for an incomplete journey."""
        if not self.slack_client:
            return

        card_display = f"{card_name}'s Card" if card_name else f"Card {card_id[-4:]}"

        if missing_action == "tag off":
            emoji = "⚠️"
            alert_type = "Missing Tag Off"
        else:
            emoji = "🔔"
            alert_type = "Missing Tag On"

        blocks: List[Dict[str, Any]] = [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": f"{emoji} {alert_type} Detected - {card_display}",
                },
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*Incomplete journey {journey_id}:* {existing_type} without {missing_action}",
                },
            },
            {"type": "divider"},
            {
                "type": "section",
                "fields": [
                    {
                        "type": "mrkdwn",
                        "text": f"*{existing_type}:*\n{existing_time}\n{existing_location}",
                    },
                ],
            },
            {"type": "divider"},
        ]

        try:
            if self.config.slack_channel is None:
                logger.error(
                    "Slack channel is not configured; cannot send mismatch notification."
                )
                return
            self.slack_client.chat_postMessage(
                channel=self.config.slack_channel,
                icon_emoji=":warning:",
                blocks=blocks,
                text=f"{alert_type}: Journey {journey_id} - {existing_type} without {missing_action}",
            )
        except SlackApiError as e:
            logger.error(f"Mismatch notification failed: {e}")

    def scrape_card(
        self, card_id: str, card_name: Optional[str] = None
    ) -> Optional[int]:
        """Scrape transactions for a single card.

        Returns the count of new transactions, or None if the fetch failed.
        """
        transactions = self.fetch_transactions(card_id)
        if transactions is None:
            return None

        # Sort transactions by datetime to ensure chronological order for notifications
        transactions.sort(key=lambda t: t.get("transactiondatetime", ""))

        new_transactions: List[Transaction] = []
        with self.database_connection() as conn:
            # Insert all transactions
            for transaction in transactions:
                txn = self.process_transaction(card_id, card_name, transaction)
                if not txn:
                    continue

                try:
                    conn.execute(
                        """INSERT INTO transactions (
                            card_id, card_name, cardtransactionid, description, location,
                            transactiondatetime, hop_balance_display, value,
                            value_display, journey_id, refundrequested,
                            refundable_value, transaction_type_description,
                            transaction_type
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        txn,
                    )
                    new_transactions.append(txn)
                    logger.info(
                        f"New transaction: {txn.cardtransactionid} for card {card_id} ({card_name or 'unnamed'})"
                    )

                except sqlite3.IntegrityError:
                    # Transaction already exists
                    pass

        # Send notifications after commit so crashes don't cause repeated messages
        if new_transactions:
            with self.database_connection() as conn:
                for txn in new_transactions:
                    self.send_slack_notification(txn, conn)

                new_journey_ids = {txn.journey_id for txn in new_transactions}
                self._check_new_transactions_for_mismatch(
                    card_id, card_name, new_journey_ids, conn
                )

        return len(new_transactions)

    def run_once(self) -> bool:
        """Run one complete scraping cycle. Returns success status."""
        start_time = datetime.now(AUCKLAND_TZ)

        # Ensure we have a valid session
        if not self.session or not self._test_session():
            logger.info("Creating new session")
            if not self.login():
                return False

        # Scrape all cards
        total_new = 0
        failed_cards = []
        for card_id, card_name in self.config.cards.items():
            logger.info(f"Scraping card: {card_id} ({card_name or 'unnamed'})")
            new_count = self.scrape_card(card_id, card_name)
            if new_count is None:
                failed_cards.append(card_id)
            else:
                total_new += new_count

        if failed_cards:
            # Drop the session so the next cycle logs in again rather than
            # reusing one that is quietly failing
            logger.warning(
                f"Fetch failed for {len(failed_cards)} card(s); discarding session"
            )
            self.session = None
            return False

        duration = (datetime.now(AUCKLAND_TZ) - start_time).total_seconds()
        logger.info(
            f"Scraping completed in {duration:.1f}s. New transactions: {total_new}"
        )

        # Refresh GTFS after scraping so a slow or broken feed never delays
        # transaction notifications
        self.refresh_gtfs()
        return True

    def _test_session(self) -> bool:
        """Test if current session is still valid."""
        if not self.session:
            return False

        try:
            # Try to access a protected endpoint with the first card
            first_card_id = next(iter(self.config.cards.keys()))
            r = self.session.get(
                f"https://at.govt.nz/hop/cards/{first_card_id}/transactions", timeout=10
            )
            # An expired session still gets a 200, but with an HTML page
            # instead of the JSON transaction list
            return r.status_code == 200 and "Transactions" in r.json()
        except (requests.RequestException, ValueError, TypeError):
            return False

    def run(self) -> None:
        """Main run loop with error recovery."""
        logger.info("AT HOP scraper starting...")

        # Initial setup
        self.ensure_database()

        # Wait before first run (in case of restart due to error)
        if self.config.startup_delay > 0:
            logger.info(f"Waiting {self.config.startup_delay}s before first run...")
            time.sleep(self.config.startup_delay)

        consecutive_failures = 0
        while True:
            try:
                if self.run_once():
                    consecutive_failures = 0
                else:
                    consecutive_failures += 1

                # Exponential backoff on failures (capped at 30 minutes)
                if consecutive_failures > 0:
                    wait_time = min(
                        60 * (2 ** (consecutive_failures - 1)), 1800  # Cap at 30min
                    )
                    logger.warning(
                        f"Backing off for {wait_time}s due to {consecutive_failures} failures"
                    )
                    time.sleep(wait_time)
                else:
                    logger.info(f"Sleeping for {self.config.period}s...")
                    time.sleep(self.config.period)

            except KeyboardInterrupt:
                logger.info("Shutdown requested")
                break
            except Exception as e:
                logger.exception(f"Unexpected error: {e}")
                consecutive_failures += 1
                time.sleep(60)


if __name__ == "__main__":
    config = Config()
    scraper = ATHopScraper(config)
    scraper.run()
