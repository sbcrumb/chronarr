"""
FastAPI routes for Chronarr - extracted from main chronarr.py for modular architecture
"""
import os
import re
import hmac
import hashlib
import secrets
import json
import uuid
import requests
import asyncio
import tempfile
import multiprocessing
from collections import deque
from pathlib import Path
from datetime import datetime, timezone
from fastapi import HTTPException, BackgroundTasks, Request, Response
from typing import Optional

# Import models
from api.models import (
    SonarrWebhook, RadarrWebhook, MaintainarrWebhook, HealthResponse, TVSeasonRequest, TVEpisodeRequest,
    MovieUpdateRequest, EpisodeUpdateRequest, BulkUpdateRequest, OrphanedCleanupRequest,
    CreateScheduledCleanupRequest, UpdateScheduledCleanupRequest, ScheduledCleanupResponse, CleanupExecutionResponse,
    WizardConnectionTestRequest, WizardSaveInstanceRequest, WizardEnvRestoreRequest, WizardDeleteInstanceRequest,
    IntegrationKeyRequest, InstanceMigrationRequest, DuplicateResolveRequest,
    DateQueryRequest, DateCarryRequest
)
# Import logging utility
from utils.logging import _log
from utils.imdb_utils import parse_imdb_from_path, find_imdb_in_directory  # Phase 3: Replaced NFOManager
from utils.file_utils import path_exists_with_retry
from config.env_writer import read_env_value, upsert_env_file
# Web routes removed - handled by separate web container

# Global scan status tracking for detailed progress
scan_status = {
    "scanning": False,
    "scan_type": None,
    "scan_mode": None,
    "start_time": None,
    "current_operation": None,
    "tv_series_processed": 0,
    "tv_series_total": 0,
    "tv_series_skipped": 0,
    "movies_processed": 0,
    "movies_total": 0,
    "movies_skipped": 0,
    "current_item": None,
    "last_update": None
}


# ---------------------------
# Helper Functions
# ---------------------------

async def _read_payload(request: Request) -> dict:
    """Read webhook payload from request"""
    content_type = (request.headers.get("content-type") or "").lower()
    try:
        if "application/json" in content_type:
            return await request.json()
        form = await request.form()
        if "payload" in form:
            return json.loads(form["payload"])
        return dict(form)
    except Exception as e:
        _log("ERROR", f"Failed to read webhook payload: {e}")
        return {}


# ---------------------------
# Webhook signature verification
# ---------------------------

async def _verify_webhook_signature(request: Request, body: bytes, secret: str, header_name: str) -> None:
    """Verify HMAC-SHA256 webhook signature. Raises 403 if invalid, skips if no secret configured."""
    if not secret:
        return
    sig_header = request.headers.get(header_name, "")
    if not sig_header:
        raise HTTPException(status_code=403, detail="Missing webhook signature")
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig_header):
        raise HTTPException(status_code=403, detail="Invalid webhook signature")


# ---------------------------
# Integration key (external routers like Doorman calling POST /api/instance-migration)
# ---------------------------

_INTEGRATION_KEY_ENV = "CHRONARR_INTEGRATION_KEY"
_SECRETS_PATH = Path(".env.secrets")


def _current_integration_key() -> str:
    """Re-read from disk every call — set from the Settings page, takes
    effect immediately, nothing to restart."""
    return read_env_value(_SECRETS_PATH, _INTEGRATION_KEY_ENV)


def _require_integration_key(request: Request) -> None:
    """Gate a mutating external-integration endpoint. Unlike the Sonarr/Radarr
    webhook secrets, this one is NOT optional-if-unset — these endpoints write
    to the database on another service's say-so, so an unconfigured key means
    the endpoint refuses everything until someone sets one, rather than
    silently accepting unauthenticated calls."""
    expected = _current_integration_key()
    if not expected:
        raise HTTPException(status_code=503, detail="No integration key configured — set one on the Settings page first")
    provided = request.headers.get("X-Chronarr-Key", "")
    if not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=403, detail="Invalid or missing X-Chronarr-Key")


# ---------------------------
# Route Handlers
# ---------------------------

async def sonarr_webhook(request: Request, background_tasks: BackgroundTasks, dependencies: dict, instance: str = "sonarr"):
    """Handle Sonarr webhooks — instance name comes from the URL path."""
    tv_processor = dependencies["tv_processor"]
    batcher = dependencies["batcher"]
    config = dependencies["config"]

    try:
        body = await request.body()
        await _verify_webhook_signature(request, body, config.sonarr_webhook_secret, "X-Sonarr-Signature")
        payload = await _read_payload(request)
        if not payload:
            raise HTTPException(status_code=422, detail="Empty Sonarr payload")
        
        webhook = SonarrWebhook(**payload)
        # Short id so related log lines across the async receive -> batch ->
        # background-thread processing hop can be told apart from other
        # webhooks landing around the same time, without needing to thread it
        # through every internal call — see it again at the batch/process
        # boundaries in webhooks/webhook_batcher.py.
        req_id = uuid.uuid4().hex[:6]
        _log("INFO", f"[{instance}:{req_id}] Received Sonarr webhook: {webhook.eventType}")
        
        if webhook.eventType not in ["Download", "Upgrade", "Rename"]:
            return {"status": "ignored", "reason": f"Event type {webhook.eventType} not processed"}
        
        if not webhook.series:
            return {"status": "ignored", "reason": "No series data"}
        
        series_info = webhook.series
        series_title = series_info.get("title", "")
        imdb_id = series_info.get("imdbId", "").replace("tt", "").strip()
        if imdb_id:
            imdb_id = f"tt{imdb_id}"
        sonarr_path = series_info.get("path", "")
        
        if not imdb_id:
            _log("ERROR", f"[{instance}:{req_id}] No IMDb ID for series: {series_title}")
            return {"status": "error", "reason": "No IMDb ID"}

        # Find series path — instance-aware so a named instance's own root
        # folder mapping is used, not always the default instance's.
        series_path = tv_processor.find_series_path(series_title, imdb_id, sonarr_path, instance=instance)
        if not series_path:
            _log("ERROR", f"[{instance}:{req_id}] Could not find series directory: {series_title} ({imdb_id})")
            return {"status": "error", "reason": "Series directory not found"}

        # Extract episode data for targeted processing
        episodes_data = webhook.episodes or []
        _log("DEBUG", f"[{instance}:{req_id}] Initial episodes_data from webhook.episodes: {len(episodes_data)} episodes")
        
        # For all webhook events, if no episodes in webhook.episodes, try to extract from episodeFile
        # This ensures targeted processing for single episode operations (Download, Rename, Upgrade)
        _log("DEBUG", f"[{instance}:{req_id}] webhook.episodeFile present: {webhook.episodeFile is not None}")
        if webhook.episodeFile:
            _log("DEBUG", f"[{instance}:{req_id}] episodeFile content: {webhook.episodeFile}")
        
        if not episodes_data and webhook.episodeFile:
            episode_file = webhook.episodeFile
            # Extract season and episode from episodeFile path/filename
            season_num = episode_file.get("seasonNumber")
            episode_num = episode_file.get("episodeNumber")
            
            # If not directly available, parse from relativePath or path
            if not (season_num and episode_num):
                from utils.nfo_patterns import extract_episode_info_from_filename
                
                # Try relativePath first, then path
                file_path = episode_file.get("relativePath") or episode_file.get("path", "")
                _log("DEBUG", f"[{instance}:{req_id}] Parsing episode info from path: {file_path}")
                
                episode_info = extract_episode_info_from_filename(file_path)
                if episode_info:
                    season_num = episode_info["season"]
                    episode_num = episode_info["episode"]
                    _log("DEBUG", f"[{instance}:{req_id}] Extracted from filename - Season: {season_num}, Episode: {episode_num}")
                else:
                    _log("DEBUG", f"[{instance}:{req_id}] Could not extract season/episode from filename: {file_path}")
            
            _log("DEBUG", f"[{instance}:{req_id}] episodeFile seasonNumber: {season_num}, episodeNumber: {episode_num}")
            if season_num and episode_num:
                # Create episode data structure that matches what process_webhook_episodes expects
                episodes_data = [{
                    "seasonNumber": season_num,
                    "episodeNumber": episode_num,
                    "id": episode_file.get("id"),
                    "title": episode_file.get("title")
                    # Note: Not including dateAdded - we use database-first approach with Sonarr fallback
                }]
                _log("INFO", f"[{instance}:{req_id}] Extracted episode info from episodeFile for {webhook.eventType}: S{season_num:02d}E{episode_num:02d}")
            else:
                _log("DEBUG", f"[{instance}:{req_id}] Missing season/episode numbers in episodeFile for {webhook.eventType}")
        
        # Special handling for Rename events - Sonarr doesn't include episodeFile for renames
        # Try to find recently renamed episodes using Sonarr history API
        if not episodes_data and webhook.eventType == "Rename":
            _log("DEBUG", f"[{instance}:{req_id}] Attempting to find recently renamed episode for series {imdb_id}")
            try:
                # Get series info from Sonarr to find series ID
                series_lookup_url = f"{config.sonarr_url}/api/v3/series/lookup?term=imdbid:{imdb_id}"
                _log("DEBUG", f"[{instance}:{req_id}] Sonarr lookup for rename: {series_lookup_url}")
                
                response = requests.get(series_lookup_url, headers={"X-Api-Key": os.environ.get("SONARR_API_KEY", "")}, timeout=10)
                if response.status_code == 200:
                    series_results = response.json()
                    if series_results:
                        series_id = series_results[0].get("id")
                        _log("DEBUG", f"[{instance}:{req_id}] Found series ID {series_id} for rename lookup")
                        
                        # Get recent history for the series and filter for rename events
                        from datetime import datetime, timedelta
                        since_date = (datetime.utcnow() - timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
                        history_url = f"{config.sonarr_url}/api/v3/history?seriesId={series_id}&sortKey=date&sortDir=desc&page=1&pageSize=50"
                        _log("DEBUG", f"[{instance}:{req_id}] Checking recent rename history: {history_url}")
                        
                        history_response = requests.get(history_url, headers={"X-Api-Key": os.environ.get("SONARR_API_KEY", "")}, timeout=10)
                        if history_response.status_code == 200:
                            history_data = history_response.json()
                            all_records = history_data.get("records", [])
                            _log("DEBUG", f"[{instance}:{req_id}] Got {len(all_records)} total history records")
                            
                            # Filter for recent rename events
                            since_timestamp = datetime.utcnow() - timedelta(hours=1)
                            recent_renames = []
                            
                            for record in all_records:
                                event_type = record.get("eventType", "")
                                date_str = record.get("date", "")
                                
                                if event_type == "episodeFileRenamed" and date_str:
                                    try:
                                        event_time = datetime.strptime(date_str.replace('Z', '+00:00'), '%Y-%m-%dT%H:%M:%S.%f%z')
                                        event_time_utc = event_time.utctimetuple()
                                        if datetime(*event_time_utc[:6]) > since_timestamp:
                                            recent_renames.append(record)
                                    except:
                                        # If datetime parsing fails, include it anyway
                                        recent_renames.append(record)
                            
                            _log("DEBUG", f"[{instance}:{req_id}] Found {len(recent_renames)} recent rename events")
                            
                            if recent_renames:
                                # Take the most recent rename event
                                latest_rename = recent_renames[0]
                                _log("DEBUG", f"[{instance}:{req_id}] Processing latest rename event")
                                
                                # Extract episodeId directly from the rename event
                                episode_id = latest_rename.get("episodeId")
                                _log("DEBUG", f"[{instance}:{req_id}] Found episodeId {episode_id} in rename event")
                                
                                if episode_id:
                                    # Fetch episode details using the episodeId
                                    episode_detail_url = f"{config.sonarr_url}/api/v3/episode/{episode_id}"
                                    episode_response = requests.get(episode_detail_url, headers={"X-Api-Key": os.environ.get("SONARR_API_KEY", "")}, timeout=10)
                                    
                                    if episode_response.status_code == 200:
                                        episode_detail = episode_response.json()
                                        season_num = episode_detail.get("seasonNumber")
                                        episode_num = episode_detail.get("episodeNumber")
                                        episode_title = episode_detail.get("title")
                                        
                                        _log("DEBUG", f"[{instance}:{req_id}] Episode details - Season: {season_num}, Episode: {episode_num}, Title: {episode_title}")
                                        
                                        if season_num is not None and episode_num is not None:
                                            episodes_data = [{
                                                "seasonNumber": season_num,
                                                "episodeNumber": episode_num,
                                                "id": episode_id,
                                                "title": episode_title
                                            }]
                                            _log("INFO", f"[{instance}:{req_id}] Successfully identified renamed episode: S{season_num:02d}E{episode_num:02d} - {episode_title}")
                                        else:
                                            _log("DEBUG", f"[{instance}:{req_id}] Episode details missing season/episode numbers")
                                    else:
                                        _log("DEBUG", f"[{instance}:{req_id}] Failed to fetch episode details: {episode_response.status_code}")
                                else:
                                    _log("DEBUG", f"[{instance}:{req_id}] No episodeId found in rename event")
                            else:
                                _log("DEBUG", f"[{instance}:{req_id}] No recent rename events found in last hour")
                        else:
                            _log("DEBUG", f"[{instance}:{req_id}] Failed to get rename history: {history_response.status_code}")
                    else:
                        _log("DEBUG", f"[{instance}:{req_id}] No series found for IMDb {imdb_id}")
                else:
                    _log("DEBUG", f"[{instance}:{req_id}] Series lookup failed: {response.status_code}")
            except Exception as e:
                _log("DEBUG", f"[{instance}:{req_id}] Error finding renamed episode: {e}")
                # Continue with series processing as fallback
        
        # Force targeted mode for single-episode webhooks to prevent full series processing
        processing_mode = config.tv_webhook_processing_mode
        if episodes_data and len(episodes_data) <= 3:  # Single episode or small batch
            processing_mode = "targeted"
            _log("INFO", f"[{instance}:{req_id}] Forcing targeted mode for {len(episodes_data)} episode(s)")
        
        tv_batch_key = f"tv:{imdb_id}"
        webhook_dict = {
            'path': str(series_path),
            'series_info': series_info,
            'event_type': webhook.eventType,
            'episodes': episodes_data,
            'processing_mode': processing_mode,
            'instance': instance,
            'req_id': req_id,
        }
        batcher.add_webhook(tv_batch_key, webhook_dict, 'tv')
        
        return {"status": "accepted", "message": f"Sonarr webhook queued for {tv_batch_key}"}

    except Exception as e:
        _log("ERROR", f"[{instance}:{req_id}] Sonarr webhook error: {e}")
        raise HTTPException(status_code=422, detail=f"Invalid webhook: {e}")


async def radarr_webhook(request: Request, background_tasks: BackgroundTasks, dependencies: dict, instance: str = "radarr"):
    """Handle Radarr webhooks — instance name comes from the URL path."""
    registry = dependencies.get("registry")
    path_mapper = registry.radarr_mapper(instance) if registry else dependencies.get("path_mapper")
    batcher = dependencies["batcher"]
    config = dependencies["config"]

    try:
        body = await request.body()
        await _verify_webhook_signature(request, body, config.radarr_webhook_secret, "X-Radarr-Signature")
        payload = await _read_payload(request)
        # Short id so related log lines across the async receive -> batch ->
        # background-thread processing hop can be told apart from other
        # webhooks landing around the same time — see it again at the
        # batch/process boundaries in webhooks/webhook_batcher.py.
        req_id = uuid.uuid4().hex[:6]
        _log("INFO", f"[{instance}:{req_id}] Received Radarr webhook: {payload.get('eventType', 'Unknown')}")
        # A compact summary by default — the full payload is a multi-KB blob that
        # drowns out everything around it. Set LOG_RAW_WEBHOOK_PAYLOADS=true for
        # the old full-dump behavior when deep-debugging a specific webhook.
        _movie = payload.get('movie', {}) or {}
        _movie_file = payload.get('movieFile', {}) or {}
        _log("DEBUG", (
            f"[{instance}:{req_id}] Radarr webhook summary: title={_movie.get('title')!r} "
            f"imdb={_movie.get('imdbId')} year={_movie.get('year')} "
            f"path={_movie_file.get('path') or _movie.get('folderPath')}"
        ))
        if os.environ.get("LOG_RAW_WEBHOOK_PAYLOADS", "false").lower() == "true":
            _log("DEBUG", f"[{instance}:{req_id}] Full Radarr webhook payload: {payload}")

        # Filter supported event types (same as Sonarr: Download, Upgrade, Rename)
        event_type = payload.get('eventType', '')
        if event_type not in ["Download", "Upgrade", "Rename"]:
            return {"status": "ignored", "reason": f"Event type {event_type} not processed"}
        
        # Extract movie info
        movie_data = payload.get("movie", {})
        if not movie_data:
            _log("WARNING", f"[{instance}:{req_id}] No movie data in Radarr webhook")
            return {"status": "error", "message": "No movie data"}
        
        # Get IMDb ID for batching key
        imdb_id = movie_data.get("imdbId", "").lower()
        if not imdb_id:
            _log("WARNING", f"[{instance}:{req_id}] No IMDb ID in Radarr webhook movie data")
            return {"status": "error", "message": "No IMDb ID"}
        
        # Get movie path and map it
        movie_path = movie_data.get("folderPath") or movie_data.get("path", "")
        if not movie_path:
            _log("ERROR", f"[{instance}:{req_id}] No movie path in Radarr webhook")
            return {"status": "error", "message": "No movie path provided"}
        
        # Map the path to container path
        container_path = path_mapper.radarr_path_to_container_path(movie_path)
        _log("DEBUG", f"[{instance}:{req_id}] Mapped Radarr path {movie_path} -> {container_path}")
        
        # CRITICAL: Verify the mapped path actually exists. Retries first — on a
        # network/FUSE-backed mount the folder can briefly not be visible yet
        # right as the webhook arrives (same timing race list_video_files_with_retry
        # rides out below); a one-shot check here used to drop the webhook for
        # good instead of giving it a few seconds to catch up.
        if not path_exists_with_retry(Path(container_path)):
            _log("ERROR", f"[{instance}:{req_id}] RADARR WEBHOOK REJECTED: Mapped path does not exist: {container_path}")
            _log("ERROR", f"[{instance}:{req_id}] This prevents processing wrong movies due to path mapping issues")
            return {"status": "error", "message": f"Mapped movie path does not exist: {container_path}"}
        
        # IMDb ID won't be in the path for standard Radarr folder naming — omit the check
        
        movie_webhook_data = {
            'path': container_path,
            'movie_info': movie_data,
            'event_type': payload.get('eventType'),
            'original_payload': payload,
            'instance': instance,
            'req_id': req_id,
        }

        movie_batch_key = f"movie:{imdb_id}"
        _log("DEBUG", f"[{instance}:{req_id}] Adding Radarr webhook to batch: key={movie_batch_key}, movie_title={movie_data.get('title', 'Unknown')}, instance={instance}")
        batcher.add_webhook(movie_batch_key, movie_webhook_data, "movie")
        
        return {"status": "success", "message": f"Radarr webhook queued for {movie_batch_key}"}
        
    except Exception as e:
        _log("ERROR", f"[{instance}:{req_id}] Radarr webhook error: {e}")
        return {"status": "error", "message": str(e)}


async def maintainarr_webhook(request: Request, background_tasks: BackgroundTasks, dependencies: dict):
    """Handle Maintainarr webhooks for media deletion"""
    db = dependencies["db"]
    config = dependencies["config"]
    
    try:
        payload = await _read_payload(request)
        if not payload:
            raise HTTPException(status_code=422, detail="Empty Maintainarr payload")
        
        webhook = MaintainarrWebhook(**payload)
        _log("INFO", f"Received Maintainarr webhook: {webhook.notification_type}")
        _log("DEBUG", f"Full Maintainarr webhook payload: {payload}")
        
        # Handle test notifications differently for debugging
        notification_type = webhook.notification_type or ""
        if notification_type == "TEST_NOTIFICATION":
            return {
                "status": "test_received", 
                "message": "Test notification received successfully",
                "available_fields": {
                    "notification_type": webhook.notification_type,
                    "subject": webhook.subject,
                    "message": webhook.message,
                    "extra": webhook.extra
                },
                "debug": "This is a test notification. Real media removal events will be processed when they occur."
            }
        
        # Only process media removal notifications
        if "removed" not in notification_type.lower() and "delete" not in notification_type.lower():
            return {"status": "ignored", "reason": f"Notification type '{notification_type}' not processed"}
        
        # Parse message to extract media information
        message = webhook.message or ""
        subject = webhook.subject or ""
        extra = webhook.extra or ""
        
        # Try to extract IMDb ID from message, subject, or extra data
        import re
        imdb_pattern = r'tt\d{7,8}|\b\d{7,8}\b'
        
        imdb_id = None
        title = "Unknown Media"
        media_type = "Unknown"
        
        # Look for IMDb ID in all fields
        for field in [message, subject, extra]:
            if field:
                imdb_matches = re.findall(imdb_pattern, field)
                if imdb_matches:
                    imdb_id = imdb_matches[0]
                    if not imdb_id.startswith("tt"):
                        imdb_id = f"tt{imdb_id}"
                    break
        
        if not imdb_id:
            _log("WARNING", f"No IMDb ID found in Maintainarr webhook - Message: '{message}', Subject: '{subject}'")
            return {"status": "ignored", "reason": "No IMDb ID found in webhook payload"}
        
        # Try to extract title from subject or message
        if subject and subject.strip():
            title = subject.strip()
        elif message and message.strip():
            # Extract title from message if possible
            title_match = re.search(r'(?:movie|series|show)\s*[:\-]?\s*(.+?)(?:\s*\(|$)', message, re.IGNORECASE)
            if title_match:
                title = title_match.group(1).strip()
            else:
                title = message.strip()
        
        # Try to determine media type from message content
        if any(word in message.lower() for word in ["series", "show", "tv", "season", "episode"]):
            media_type = "Series"
        elif any(word in message.lower() for word in ["movie", "film"]):
            media_type = "Movie"
        else:
            # Try both types - first check if it's a series, then movie
            series = db.get_series_by_imdb(imdb_id)
            movie = db.get_movie_by_imdb(imdb_id)
            
            if series:
                media_type = "Series"
            elif movie:
                media_type = "Movie"
            else:
                _log("INFO", f"Media {title} ({imdb_id}) not found in database")
                return {"status": "ignored", "reason": f"Media {imdb_id} not found in database"}
        
        # Process deletion based on media type
        removed_count = 0
        removed_items = []
        
        if media_type == "Movie":
            _log("INFO", f"Processing movie deletion for {title} ({imdb_id})")
            
            # Check if movie exists in database
            movie = db.get_movie_by_imdb(imdb_id)
            if movie:
                if db.delete_movie(imdb_id):
                    removed_count += 1
                    removed_items.append(f"Movie: {title} ({imdb_id})")
                    _log("INFO", f"SUCCESS: Removed movie {title} ({imdb_id}) from database")
                else:
                    _log("WARNING", f"Failed to remove movie {title} ({imdb_id}) from database")
            else:
                _log("INFO", f"Movie {title} ({imdb_id}) not found in database")
        
        elif media_type == "Series":
            _log("INFO", f"Processing series deletion for {title} ({imdb_id})")
            
            # Check if series exists in database
            series = db.get_series_by_imdb(imdb_id)
            if series:
                # Delete all episodes for the series
                episodes_removed = db.delete_series_episodes(imdb_id)
                if episodes_removed > 0:
                    removed_count += episodes_removed
                    removed_items.append(f"Series episodes: {title} ({imdb_id}) - {episodes_removed} episodes")
                    print(f"SUCCESS: Removed {episodes_removed} episodes for series {title} ({imdb_id})")
                
                # Delete the series record
                if db.delete_series(imdb_id):
                    removed_count += 1
                    removed_items.append(f"Series: {title} ({imdb_id})")
                    _log("INFO", f"SUCCESS: Removed series {title} ({imdb_id}) from database")
                else:
                    _log("WARNING", f"Failed to remove series {title} ({imdb_id}) from database")
            else:
                _log("INFO", f"Series {title} ({imdb_id}) not found in database")
        
        # Log the cleanup operation
        if removed_count > 0:
            background_tasks.add_task(
                _log_maintainarr_cleanup,
                notification_type,
                media_type,
                title,
                imdb_id,
                removed_items,
                webhook.subject
            )
        
        return {
            "status": "success",
            "message": f"Processed {notification_type} for {title}",
            "media_type": media_type,
            "imdb_id": imdb_id,
            "removed_count": removed_count,
            "removed_items": removed_items
        }
        
    except Exception as e:
        _log("ERROR", f"Maintainarr webhook error: {e}")
        import traceback
        _log("ERROR", f"Traceback: {traceback.format_exc()}")
        return {"status": "error", "message": str(e)}


async def _log_maintainarr_cleanup(event_type: str, media_type: str, title: str, imdb_id: str, removed_items: list, collection_name: str = None):
    """Background task to log Maintainarr cleanup operations"""
    try:
        log_message = f"Maintainarr cleanup: {event_type} - {media_type} '{title}' ({imdb_id})"
        if collection_name:
            log_message += f" from collection '{collection_name}'"
        log_message += f". Removed from database: {', '.join(removed_items)}"
        
        _log("INFO", log_message)
        
        # Could extend this to write to a cleanup log file or database table
        
    except Exception as e:
        print(f"ERROR: Failed to log Maintainarr cleanup: {e}")


async def health(dependencies: dict) -> HealthResponse:
    """Health check endpoint with Radarr database status"""
    db = dependencies["db"]
    movie_processor = dependencies["movie_processor"]
    start_time = dependencies["start_time"]
    version = dependencies["version"]
    
    uptime = datetime.now(timezone.utc) - start_time
    
    # Check Chronarr database
    try:
        with db.get_connection() as conn:
            conn.execute("SELECT 1").fetchone()
        db_status = "healthy"
    except Exception as e:
        db_status = f"error: {e}"
    
    # Check Radarr database if available
    radarr_db_health = None
    overall_status = "healthy" if db_status == "healthy" else "degraded"
    
    # Get Radarr client with database access from movie processor
    try:
        if hasattr(movie_processor, 'radarr') and movie_processor.radarr:
            radarr_client = movie_processor.radarr
            if hasattr(radarr_client, 'db_client') and radarr_client.db_client:
                try:
                    radarr_db_health = radarr_client.db_client.health_check()
                    if radarr_db_health["status"] != "healthy":
                        overall_status = "degraded"
                except Exception as e:
                    radarr_db_health = {
                        "status": "error",
                        "error": str(e),
                        "tested_at": datetime.now(timezone.utc).isoformat(timespec="seconds")
                    }
                    overall_status = "degraded"
    except Exception as e:
        # If movie processor isn't available, skip database health check
        _log("DEBUG", f"Skipping Radarr database health check: {e}")

    # Per-instance status for every configured Radarr/Sonarr — not just the
    # default instance the block above checks. This is what /setup already
    # shows as connected/disconnected badges; /health was never updated to
    # report the same thing when multi-instance landed, so a dual-instance
    # user had no way to see a second instance's connection state from here.
    registry = dependencies.get("registry")
    instances = None
    if registry:
        instances = {
            "radarr": registry.all_radarr_statuses(),
            "sonarr": registry.all_sonarr_statuses(),
        }

    return HealthResponse(
        status=overall_status,
        version=version,
        uptime=str(uptime),
        database_status=db_status,
        radarr_database=radarr_db_health,
        instances=instances,
    )


async def get_stats(dependencies: dict):
    """Get database statistics"""
    db = dependencies["db"]
    try:
        return db.get_stats()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


async def batch_status(dependencies: dict):
    """Get batch queue status"""
    batcher = dependencies["batcher"]
    return batcher.get_status()


async def debug_movie_import_date(imdb_id: str, dependencies: dict):
    """Debug endpoint to analyze movie import date detection"""
    movie_processor = dependencies["movie_processor"]
    
    try:
        if not imdb_id.startswith("tt"):
            imdb_id = f"tt{imdb_id}"
            
        _log("DEBUG", f"=== MOVIE IMPORT DATE: {imdb_id} ===")
        
        if not (os.environ.get("RADARR_URL") and os.environ.get("RADARR_API_KEY")):
            return {
                "error": "Radarr not configured", 
                "imdb_id": imdb_id,
                "radarr_configured": False
            }
        
        # Create Radarr client
        from clients.radarr_client import RadarrClient
        radarr_client = RadarrClient(
            os.environ.get("RADARR_URL"),
            os.environ.get("RADARR_API_KEY")
        )
        
        # Look up movie
        movie_obj = radarr_client.movie_by_imdb(imdb_id)
        if not movie_obj:
            return {
                "error": f"Movie not found in Radarr for IMDb ID {imdb_id}",
                "imdb_id": imdb_id,
                "radarr_configured": True,
                "movie_found": False
            }
            
        movie_id = movie_obj.get("id")
        movie_title = movie_obj.get("title")
        
        print(f"INFO: Found movie: {movie_title} (Radarr ID: {movie_id})")
        
        # Test the FULL movie processing pipeline (not just database lookup)
        print(f"INFO: === TESTING FULL MOVIE PROCESSING PIPELINE ===")
        
        # Create a dummy path for testing the decision logic
        dummy_path = Path("/tmp/test")
        
        try:
            # Use the global movie processor instance to test full decision logic
            if movie_processor:
                # First check external clients configuration
                print(f"INFO: === CHECKING EXTERNAL CLIENTS CONFIG ===")
                try:
                    tmdb_key = os.environ.get("TMDB_API_KEY", "")
                    print(f"INFO: TMDB API Key configured: {'✅ YES' if tmdb_key else '❌ NO'}")
                    if tmdb_key:
                        print(f"INFO: TMDB API Key length: {len(tmdb_key)} chars")
                    
                    # Check if external clients exist
                    external_clients_available = hasattr(movie_processor, 'external_clients') and movie_processor.external_clients
                    print(f"INFO: External clients initialized: {'✅ YES' if external_clients_available else '❌ NO'}")
                    
                except Exception as e:
                    print(f"ERROR: Error checking external clients config: {e}")
                
                # Test the full decision logic (including TMDB fallback)
                final_date, final_source, released = movie_processor._decide_movie_dates(
                    imdb_id, dummy_path, should_query=True, existing=None
                )
                
                print(f"INFO: === FULL PIPELINE RESULT ===")
                print(f"INFO: Final date: {final_date}")
                print(f"INFO: Final source: {final_source}")
                print(f"INFO: Released (theater): {released}")
                
                return {
                    "imdb_id": imdb_id,
                    "radarr_configured": True,
                    "movie_found": True,
                    "movie_title": movie_title,
                    "movie_id": movie_id,
                    "full_pipeline_test": {
                        "final_date": final_date,
                        "final_source": final_source,
                        "theater_release": released,
                        "decision_logic": "✅ TESTED FULL PIPELINE INCLUDING TMDB FALLBACK"
                    },
                    "database_only_test": {
                        "radarr_db_result": radarr_client.get_movie_import_date(movie_id, fallback_to_file_date=True),
                        "note": "This is just the database part - fallback happens in full pipeline"
                    },
                    "debug_info": {
                        "radarr_url": os.environ.get("RADARR_URL"),
                        "movie_digital_release": movie_obj.get("digitalRelease"),
                        "movie_in_cinemas": movie_obj.get("inCinemas"),
                        "movie_physical_release": movie_obj.get("physicalRelease"),
                        "movie_folder_path": movie_obj.get("folderPath")
                    }
                }
            else:
                print("ERROR: Movie processor not available - testing database only")
                # Fallback to database-only testing
                import_date, source = radarr_client.get_movie_import_date(movie_id, fallback_to_file_date=True)
                return {
                    "error": "Movie processor not available - only database test performed",
                    "imdb_id": imdb_id,
                    "radarr_configured": True,
                    "movie_found": True,
                    "movie_title": movie_title,
                    "movie_id": movie_id,
                    "detected_import_date": import_date,
                    "import_source": source,
                    "debug_info": {
                        "note": "FULL PIPELINE TEST FAILED - movie processor not initialized"
                    }
                }
                
        except Exception as pipeline_error:
            print(f"ERROR: Full pipeline test failed: {pipeline_error}")
            # Fallback to database-only testing
            import_date, source = radarr_client.get_movie_import_date(movie_id, fallback_to_file_date=True)
            return {
                "pipeline_error": str(pipeline_error),
                "imdb_id": imdb_id,
                "radarr_configured": True,
                "movie_found": True,
                "movie_title": movie_title,
                "movie_id": movie_id,
                "detected_import_date": import_date,
                "import_source": source,
                "debug_info": {
                    "note": "FULL PIPELINE TEST FAILED - showing database-only result"
                }
            }
        
    except Exception as e:
        print(f"ERROR: Debug endpoint error for {imdb_id}: {e}")
        return {
            "error": str(e),
            "imdb_id": imdb_id,
            "success": False
        }


async def debug_movie_history(imdb_id: str, dependencies: dict):
    """Detailed history analysis for a movie"""
    movie_processor = dependencies["movie_processor"]
    
    try:
        if not imdb_id.startswith("tt"):
            imdb_id = f"tt{imdb_id}"
            
        print(f"INFO: === DETAILED HISTORY ANALYSIS: {imdb_id} ===")
        
        # This would need the rest of the implementation from the original function
        # For now, returning a placeholder
        return {
            "imdb_id": imdb_id,
            "message": "History analysis endpoint - implementation needed"
        }
        
    except Exception as e:
        print(f"ERROR: Debug history endpoint error for {imdb_id}: {e}")
        return {
            "error": str(e),
            "imdb_id": imdb_id,
            "success": False
        }


async def manual_scan(background_tasks: BackgroundTasks, path: Optional[str] = None, scan_type: str = "both", scan_mode: str = "smart", dependencies: dict = None):
    """Manual scan endpoint with smart optimization modes"""
    config = dependencies["config"]
    nfo_manager = dependencies.get("nfo_manager")
    tv_processor = dependencies["tv_processor"]
    movie_processor = dependencies["movie_processor"]
    
    if scan_type not in ["both", "tv", "movies"]:
        raise HTTPException(status_code=400, detail="scan_type must be 'both', 'tv', or 'movies'")
    
    if scan_mode not in ["smart", "full", "incomplete"]:
        raise HTTPException(status_code=400, detail="scan_mode must be 'smart', 'full', or 'incomplete'")
    
    async def run_scan():
        from datetime import datetime, timezone
        import time
        import os
        start_time = datetime.now()
        
        # Handle timezone display - check if TZ is set in container
        try:
            tz_name = os.environ.get('TZ')
            if tz_name:
                # TZ is set, so datetime.now() already returns local time
                local_start = start_time
                tz_display = f" ({tz_name})"
            else:
                # No TZ set, assume container is UTC and convert to Eastern
                import zoneinfo
                local_tz = zoneinfo.ZoneInfo("America/New_York")
                local_start = start_time.replace(tzinfo=timezone.utc).astimezone(local_tz)
                tz_display = " (EDT/EST)"
        except:
            # Ultimate fallback - just show time as-is with note
            local_start = start_time
            tz_display = " (container time)"
            
        print(f"🚀 MANUAL SCAN STARTED: {scan_type} scan (mode: {scan_mode}) initiated at {local_start.strftime('%Y-%m-%d %H:%M:%S')}{tz_display}")
        
        # Initialize scan tracking
        start_scan_tracking(scan_type, scan_mode)
        
        # Initialize counters for scan statistics
        tv_series_total = 0
        tv_series_skipped = 0
        tv_series_processed = 0
        movie_total = 0
        movie_skipped = 0
        movie_processed = 0

        # Build folder-name → IMDb indexes from Radarr/Sonarr at scan start.
        # Used as a fallback when filesystem detection finds no IMDb ID in the
        # folder or file name (standard Radarr/Sonarr naming like "Movie (Year)").
        radarr_path_index = {}
        sonarr_path_index = {}

        def _unc_basename(p):
            r"""Return the last path component of p, handling both POSIX and
            Windows/UNC paths (pathlib on Linux treats backslash as a literal
            character, so Path(r'\\NAS\share\Movie (2013)').name returns the
            whole string rather than 'Movie (2013)')."""
            p = str(p)
            if '\\' in p:
                # Normalise to backslash, split, drop empty segments (UNC leading \\)
                parts = [x for x in p.replace('/', '\\').split('\\') if x]
                return parts[-1] if parts else ''
            return Path(p).name

        radarr_db = getattr(movie_processor, 'radarr_db', None)
        if radarr_db:
            try:
                for m in radarr_db.get_all_movies():
                    p, imdb = m.get('path'), m.get('imdb_id')
                    if p and imdb:
                        radarr_path_index[_unc_basename(p)] = imdb
                print(f"INFO: Radarr path index built — {len(radarr_path_index)} movies")
            except Exception as e:
                print(f"WARNING: Could not build Radarr path index: {e}")

        sonarr = getattr(tv_processor, 'sonarr', None)
        if sonarr:
            try:
                for s in sonarr.get_all_series():
                    p = s.get('path')
                    # Sonarr API returns imdbId (camelCase), not imdb_id
                    imdb = s.get('imdbId') or s.get('imdb_id')
                    if p and imdb:
                        sonarr_path_index[_unc_basename(p)] = imdb
                print(f"INFO: Sonarr path index built — {len(sonarr_path_index)} series")
            except Exception as e:
                print(f"WARNING: Could not build Sonarr path index: {e}")
        def translate_host_path_to_container(path_str):
            """Translate host paths to container paths for Docker volume mounts"""
            path_str = str(path_str)
            # Handle the common Docker volume mount: /mnt/unionfs/Media/ -> /media/
            if path_str.startswith('/mnt/unionfs/Media/'):
                container_path = path_str.replace('/mnt/unionfs/Media/', '/media/')
                _log("DEBUG", f"Translated host path '{path_str}' to container path '{container_path}'")
                return container_path
            # Handle case where user enters /Media/ instead of /media/ (case sensitivity)
            elif path_str.startswith('/Media/'):
                container_path = path_str.replace('/Media/', '/media/')
                _log("DEBUG", f"Fixed case sensitivity '{path_str}' to container path '{container_path}'")
                return container_path
            return path_str
        
        paths_to_scan = []
        if path:
            translated_path = translate_host_path_to_container(path)
            resolved = Path(translated_path).resolve()
            allowed = [p.resolve() for p in config.tv_paths + config.movie_paths]
            if not any(str(resolved).startswith(str(a)) for a in allowed):
                _log("WARNING", f"Manual scan rejected — path not in allowed directories: {resolved}")
                return
            paths_to_scan = [resolved]
            _log("DEBUG", f"Manual scan with specific path: {path} -> {resolved}")
        else:
            if scan_type in ["both", "tv"]:
                paths_to_scan.extend(config.tv_paths)
            if scan_type in ["both", "movies"]:  
                paths_to_scan.extend(config.movie_paths)
        
        for scan_path in paths_to_scan:
            _log("DEBUG", f"Checking scan_path: {scan_path}, exists: {scan_path.exists()}")
            if not scan_path.exists():
                _log("DEBUG", f"Path does not exist, skipping: {scan_path}")
                continue
                
            _log("DEBUG", f"scan_type={scan_type}, path={path}, scan_path in tv_paths: {scan_path in config.tv_paths}")
            if scan_type in ["both", "tv"] and (scan_path in config.tv_paths or path):
                # Handle specific season/episode path
                _log("DEBUG", f"Entered TV processing branch")
                if path and scan_path.name.lower().startswith('season'):
                    _log("DEBUG", f"Taking season processing path")
                    # Single season processing
                    series_path = scan_path.parent
                    shutdown_event = dependencies.get("shutdown_event")
                    if parse_imdb_from_path(series_path):  # Phase 3: imdb_utils
                        print(f"INFO: Processing single season: {scan_path}")
                        try:
                            tv_processor.process_season(series_path, scan_path)
                        except Exception as e:
                            print(f"ERROR: Failed processing season {scan_path}: {e}")
                elif path and (scan_path.is_symlink() or scan_path.is_file()) and scan_path.suffix.lower() in ('.mkv', '.mp4', '.avi'):
                    _log("DEBUG", f"Taking single episode processing path")
                    # Single episode processing
                    season_path = scan_path.parent
                    series_path = season_path.parent
                    shutdown_event = dependencies.get("shutdown_event")
                    if parse_imdb_from_path(series_path):  # Phase 3: imdb_utils
                        print(f"INFO: Processing single episode: {scan_path}")
                        try:
                            tv_processor.process_episode_file(series_path, season_path, scan_path)
                        except Exception as e:
                            print(f"ERROR: Failed processing episode {scan_path}: {e}")
                else:
                    _log("DEBUG", f"Taking series processing path")
                    # Check if this path itself is a series (has IMDb ID in directory name or NFO files)
                    shutdown_event = dependencies.get("shutdown_event")
                    imdb_id = parse_imdb_from_path(scan_path)  # Phase 3: imdb_utils
                    _log("DEBUG", f"Manual scan IMDb detection for {scan_path}: {imdb_id}")
                    if imdb_id:
                        try:
                            # Determine force_scan based on scan mode
                            force_scan = (scan_mode == "full")
                            _log("DEBUG", f"Processing series {scan_path} with force_scan={force_scan}, scan_mode={scan_mode}")
                            result = tv_processor.process_series(scan_path, force_scan=force_scan, scan_mode=scan_mode)
                            tv_series_total += 1
                            if result == "skipped":
                                tv_series_skipped += 1
                            elif result == "processed":
                                tv_series_processed += 1
                        except Exception as e:
                            print(f"ERROR: Failed processing TV series {scan_path}: {e}")
                            tv_series_total += 1
                    else:
                        # Full series processing - scan subdirectories
                        import re
                        
                        # Count total series first for progress tracking
                        tv_series_list = []
                        for item in scan_path.iterdir():
                            # Check for shutdown signal during series discovery
                            shutdown_event = dependencies.get("shutdown_event")
                            if shutdown_event and shutdown_event.is_set():
                                print("INFO: ⚠️ SHUTDOWN SIGNAL RECEIVED - Stopping series discovery")
                                return
                                
                            if (item.is_dir() and 
                                not item.name.lower().startswith('season') and
                                not re.match(r'^season\s+\d+$', item.name, re.IGNORECASE)):
                                
                                # Check for IMDb ID in directory name (Phase 3: imdb_utils)
                                imdb_id = parse_imdb_from_path(item)
                                if imdb_id:
                                    tv_series_list.append(item)
                                else:
                                    # Log missing IMDb ID for TV series
                                    try:
                                        db = dependencies.get("db")
                                        db.add_missing_imdb(
                                            file_path=str(item),
                                            media_type="tv",
                                            folder_name=item.name,
                                            filename=None,
                                            notes=f"TV series directory without IMDb ID detected during scan"
                                        )
                                        print(f"⚠️ Missing IMDb ID: TV series {item.name} - logged for manual review")
                                    except Exception as e:
                                        print(f"❌ Failed to log missing IMDb for TV series {item.name}: {e}")
                        
                        tv_series_count = len(tv_series_list)
                        update_scan_status("tv", tv_series_total=tv_series_count)
                        print(f"INFO: Found {tv_series_count} TV series to process")
                        
                        tv_count = 0
                        for item in tv_series_list:
                            # Check for shutdown signal at start of each item
                            shutdown_event = dependencies.get("shutdown_event")
                            if shutdown_event and shutdown_event.is_set():
                                print("INFO: ⚠️ SHUTDOWN SIGNAL RECEIVED - Stopping scan gracefully")
                                return
                                
                            tv_count += 1
                            update_scan_status(current_item=item.name, tv_series_processed=tv_count)
                            
                            try:
                                # Determine force_scan based on scan mode
                                force_scan = (scan_mode == "full")
                                result = tv_processor.process_series(item, force_scan=force_scan, scan_mode=scan_mode)
                                tv_series_total += 1
                                if result == "skipped":
                                    tv_series_skipped += 1
                                elif result == "processed":
                                    tv_series_processed += 1
                            except Exception as e:
                                print(f"ERROR: Failed processing TV series {item}: {e}")
                                tv_series_total += 1
                            
                            # Yield control every TV series to allow other requests  
                            if tv_count % 1 == 0:
                                await asyncio.sleep(0.2)  # 200ms yield to process other requests
                                print(f"INFO: Processed {tv_count} TV series, yielding to other requests...")
                                
                                # Check for shutdown signal
                                shutdown_event = dependencies.get("shutdown_event")
                                if shutdown_event and shutdown_event.is_set():
                                    print("INFO: ⚠️ SHUTDOWN SIGNAL RECEIVED - Stopping scan gracefully")
                                    return
            
            if scan_type in ["both", "movies"] and scan_path in config.movie_paths:
                print(f"INFO: Scanning movies in: {scan_path}")
                update_scan_status("movies", current_item="Counting movies...")
                
                # Count total movies first for progress tracking
                movie_list = []
                for item in scan_path.iterdir():
                    # Check for shutdown signal during movie discovery
                    shutdown_event = dependencies.get("shutdown_event")
                    if shutdown_event and shutdown_event.is_set():
                        print("INFO: ⚠️ SHUTDOWN SIGNAL RECEIVED - Stopping movie discovery")
                        return
                        
                    if item.is_dir():
                        # Check for IMDb ID in directory name (Phase 3: imdb_utils)
                        imdb_id = find_imdb_in_directory(item)
                        if imdb_id:
                            movie_list.append(item)
                        else:
                            # Log missing IMDb ID for movie
                            try:
                                db = dependencies.get("db")
                                db.add_missing_imdb(
                                    file_path=str(item),
                                    media_type="movie",
                                    folder_name=item.name,
                                    filename=None,
                                    notes=f"Movie directory without IMDb ID detected during scan"
                                )
                                print(f"⚠️ Missing IMDb ID: Movie {item.name} - logged for manual review")
                            except Exception as e:
                                print(f"❌ Failed to log missing IMDb for movie {item.name}: {e}")
                
                movie_total_count = len(movie_list)
                update_scan_status(movies_total=movie_total_count)
                print(f"INFO: Found {movie_total_count} movies to process")
                
                movie_count = 0
                for item in movie_list:
                    # Check for shutdown signal at start of each movie
                    shutdown_event = dependencies.get("shutdown_event")
                    if shutdown_event and shutdown_event.is_set():
                        print("INFO: ⚠️ SHUTDOWN SIGNAL RECEIVED - Stopping scan gracefully")
                        return
                        
                    movie_count += 1
                    update_scan_status(current_item=item.name, movies_processed=movie_count)
                    print(f"INFO: Processing movie: {item.name}")
                    try:
                        # Determine force_scan based on scan mode
                        force_scan = (scan_mode == "full")
                        shutdown_event = dependencies.get("shutdown_event")
                        result = movie_processor.process_movie(item, webhook_mode=False, force_scan=force_scan, scan_mode=scan_mode, shutdown_event=shutdown_event)
                        movie_total += 1
                        if result == "skipped":
                            movie_skipped += 1
                        elif result == "processed":
                            movie_processed += 1
                        elif result == "no_video_files":
                            print(f"INFO: Skipped empty directory: {item.name}")
                            movie_skipped += 1
                        elif result == "shutdown":
                            print("INFO: ⚠️ SHUTDOWN SIGNAL RECEIVED - Stopping movie scan gracefully")
                            return
                    except Exception as e:
                        print(f"ERROR: Failed processing movie {item}: {e}")
                        movie_total += 1
                    
                    # Yield control every 2 movies to allow other requests (webhooks, web interface)
                    if movie_count % 2 == 0:
                        await asyncio.sleep(0.2)  # 200ms yield to process other requests
                        print(f"INFO: Processed {movie_count} movies, yielding to other requests...")
                        
                        # Check for shutdown signal
                        shutdown_event = dependencies.get("shutdown_event")
                        if shutdown_event and shutdown_event.is_set():
                            print("INFO: ⚠️ SHUTDOWN SIGNAL RECEIVED - Stopping scan gracefully")
                            return
                        
                print(f"INFO: Completed movie scan: {movie_count} movies processed in {scan_path}")
        
        # Log scan completion with duration
        end_time = datetime.now()
        duration = end_time - start_time
        duration_str = str(duration).split('.')[0]  # Remove microseconds
        
        # Use same timezone logic as start
        try:
            tz_name = os.environ.get('TZ')
            if tz_name:
                # TZ is set, so datetime.now() already returns local time
                local_end = end_time
                tz_display = f" ({tz_name})"
            else:
                # No TZ set, assume container is UTC and convert to Eastern
                import zoneinfo
                local_tz = zoneinfo.ZoneInfo("America/New_York")
                local_end = end_time.replace(tzinfo=timezone.utc).astimezone(local_tz)
                tz_display = " (EDT/EST)"
        except:
            local_end = end_time
            tz_display = " (container time)"
            
        print(f"✅ MANUAL SCAN COMPLETED: {scan_type} scan (mode: {scan_mode}) finished at {local_end.strftime('%Y-%m-%d %H:%M:%S')}{tz_display}")
        print(f"⏱️ MANUAL SCAN DURATION: {duration_str} (total time: {duration.total_seconds():.1f} seconds)")
        
        # Stop scan tracking
        stop_scan_tracking()
        
        # Print optimization statistics for TV scans
        if scan_type in ["both", "tv"] and tv_series_total > 0:
            print(f"📊 TV SCAN OPTIMIZATION: Total: {tv_series_total}, Processed: {tv_series_processed}, Skipped: {tv_series_skipped}")
            if tv_series_skipped > 0:
                skip_percentage = (tv_series_skipped / tv_series_total) * 100
                print(f"⚡ TV PERFORMANCE BOOST: {tv_series_skipped}/{tv_series_total} series skipped ({skip_percentage:.1f}% time saved!)")
        
        # Print optimization statistics for movie scans
        if scan_type in ["both", "movies"] and movie_total > 0:
            print(f"📊 MOVIE SCAN OPTIMIZATION: Total: {movie_total}, Processed: {movie_processed}, Skipped: {movie_skipped}")
            if movie_skipped > 0:
                skip_percentage = (movie_skipped / movie_total) * 100
                print(f"⚡ MOVIE PERFORMANCE BOOST: {movie_skipped}/{movie_total} movies skipped ({skip_percentage:.1f}% time saved!)")
        
        # Print combined optimization statistics for "both" scans
        if scan_type == "both" and (tv_series_total > 0 or movie_total > 0):
            total_items = tv_series_total + movie_total
            total_skipped = tv_series_skipped + movie_skipped
            total_processed = tv_series_processed + movie_processed
            if total_skipped > 0:
                overall_skip_percentage = (total_skipped / total_items) * 100
                print(f"🎯 OVERALL OPTIMIZATION: {total_skipped}/{total_items} items skipped ({overall_skip_percentage:.1f}% total time saved!)")
    
    background_tasks.add_task(run_scan)
    return {"status": "started", "message": f"Manual {scan_type} scan started (mode: {scan_mode})"}


async def scan_tv_season(background_tasks: BackgroundTasks, request: TVSeasonRequest, dependencies: dict):
    """Scan a specific TV season - URL-safe endpoint"""
    nfo_manager = dependencies.get("nfo_manager")
    tv_processor = dependencies["tv_processor"]
    
    try:
        series_dir = Path(request.series_path)
        season_dir = series_dir / request.season_name
        
        if not series_dir.exists():
            raise HTTPException(status_code=404, detail=f"Series path not found: {request.series_path}")
        if not season_dir.exists():
            raise HTTPException(status_code=404, detail=f"Season path not found: {season_dir}")
        
        imdb_id = parse_imdb_from_path(series_dir)  # Phase 3: imdb_utils
        if not imdb_id:
            raise HTTPException(status_code=400, detail="No IMDb ID found in series path")

        async def process_season():
            print(f"INFO: Processing TV season: {season_dir}")
            try:
                tv_processor.process_season(series_dir, season_dir)
            except Exception as e:
                print(f"ERROR: Failed processing season {season_dir}: {e}")
        
        background_tasks.add_task(process_season)
        return {"status": "started", "message": f"Season scan started for {request.season_name}"}
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


async def scan_tv_episode(background_tasks: BackgroundTasks, request: TVEpisodeRequest, dependencies: dict):
    """Scan a specific TV episode - URL-safe endpoint"""
    nfo_manager = dependencies.get("nfo_manager")
    tv_processor = dependencies["tv_processor"]
    
    try:
        series_dir = Path(request.series_path)
        season_dir = series_dir / request.season_name
        episode_file = season_dir / request.episode_name
        
        if not series_dir.exists():
            raise HTTPException(status_code=404, detail=f"Series path not found: {request.series_path}")
        if not episode_file.exists():
            raise HTTPException(status_code=404, detail=f"Episode file not found: {episode_file}")
        
        imdb_id = parse_imdb_from_path(series_dir)  # Phase 3: imdb_utils
        if not imdb_id:
            raise HTTPException(status_code=400, detail="No IMDb ID found in series path")

        async def process_episode():
            print(f"INFO: Processing TV episode: {episode_file}")
            try:
                tv_processor.process_episode_file(series_dir, season_dir, episode_file)
            except Exception as e:
                print(f"ERROR: Failed processing episode {episode_file}: {e}")
        
        background_tasks.add_task(process_episode)
        return {"status": "started", "message": f"Episode scan started for {request.episode_name}"}
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


async def test_bulk_update(dependencies: dict):
    """Test bulk update functionality without modifying data"""
    try:
        from clients.radarr_db_client import RadarrDbClient
        
        # Test Radarr database
        radarr_db = RadarrDbClient.from_env()
        if not radarr_db:
            return {"status": "error", "message": "Radarr database connection failed"}
        
        # Test query execution
        query = 'SELECT COUNT(*) FROM "Movies" m JOIN "MovieMetadata" mm ON m."MovieMetadataId" = mm."Id" WHERE mm."ImdbId" IS NOT NULL'
        with radarr_db._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query)
            movie_count = cursor.fetchone()[0]
        
        return {
            "status": "success", 
            "message": "Bulk update test passed",
            "movies_with_imdb": movie_count,
            "database_type": radarr_db.db_type
        }
    except Exception as e:
        return {"status": "error", "message": f"Bulk update test failed: {e}"}


async def test_movie_scan(dependencies: dict):
    """Test movie directory scanning logic"""
    config = dependencies["config"]
    nfo_manager = dependencies.get("nfo_manager")
    
    try:
        results = []
        for path in config.movie_paths:
            path_result = {
                "path": str(path),
                "exists": path.exists(),
                "movies_found": 0
            }
            
            if path.exists():
                for item in path.iterdir():
                    if item.is_dir() and find_imdb_in_directory(item):  # Phase 3: imdb_utils
                        path_result["movies_found"] += 1
            
            results.append(path_result)
        
        total_movies = sum(r["movies_found"] for r in results)
        return {
            "status": "success",
            "message": f"Movie scan test found {total_movies} movies",
            "path_results": results
        }
    except Exception as e:
        return {"status": "error", "message": f"Movie scan test failed: {e}"}


async def trigger_bulk_update(background_tasks: BackgroundTasks, dependencies: dict):
    """Trigger bulk update of all movies"""
    async def run_bulk_update():
        try:
            from bulk_update_movies import bulk_update_all_movies
            success = bulk_update_all_movies()
            print(f"INFO: Bulk update completed: {'success' if success else 'failed'}")
        except Exception as e:
            print(f"ERROR: Bulk update error: {e}")
    
    background_tasks.add_task(run_bulk_update)
    return {"status": "started", "message": "Bulk update started"}


async def debug_movie_priority_logic(imdb_id: str, dependencies: dict):
    """Debug endpoint showing how MOVIE_PRIORITY affects date selection"""
    config = dependencies["config"]
    movie_processor = dependencies["movie_processor"]
    
    try:
        if not imdb_id.startswith("tt"):
            imdb_id = f"tt{imdb_id}"
        
        result = {
            "imdb_id": imdb_id,
            "movie_priority": config.movie_priority,
            "release_date_priority": config.release_date_priority,
            "priority_explanation": "",
            "date_sources": {},
            "selected_date": None,
            "selected_source": None
        }
        
        # Get Radarr import date
        if movie_processor.radarr.api_key:
            radarr_movie = movie_processor.radarr.movie_by_imdb(imdb_id)
            if radarr_movie:
                movie_id = radarr_movie.get("id")
                if movie_id:
                    import_date, import_source = movie_processor.radarr.get_movie_import_date(movie_id)
                    if import_date:
                        result["date_sources"]["radarr_import"] = {
                            "date": import_date,
                            "source": import_source
                        }
        
        # Get digital release dates with detailed logging
        digital_date, digital_source = movie_processor._get_digital_release_date(imdb_id)
        if digital_date:
            result["date_sources"]["digital_release"] = {
                "date": digital_date,
                "source": digital_source
            }
        else:
            # Add debug info about why digital date wasn't found
            candidates = movie_processor.external_clients.get_digital_release_candidates(imdb_id)
            result["date_sources"]["digital_release_debug"] = {
                "candidates_found": len(candidates),
                "candidates": candidates[:3] if candidates else [],  # Show first 3
                "reason": digital_source if digital_source else "no_digital_dates_found"
            }
        
        # Show priority logic
        if config.movie_priority == "import_then_digital":
            priority_list = " → ".join(config.release_date_priority)
            result["priority_explanation"] = f"1st: Radarr import history, 2nd: Release dates ({priority_list}), 3rd: file mtime. Note: If import is only file date, prefer reasonable release dates."
            
            radarr_import = result["date_sources"].get("radarr_import")
            digital_release = result["date_sources"].get("digital_release")
            
            # Check for file date fallback logic
            if radarr_import and radarr_import["source"] == "radarr:db.file.dateAdded" and digital_release:
                # Test the smart logic
                would_prefer_digital = movie_processor._should_prefer_release_over_file_date(
                    digital_release["date"],
                    digital_release["source"], 
                    None,  # We don't have theatrical date in this debug context
                    imdb_id
                )
                result["file_date_detected"] = True
                result["would_prefer_digital"] = would_prefer_digital
                
                if would_prefer_digital:
                    result["selected_date"] = digital_release["date"]
                    result["selected_source"] = digital_release["source"] + " (preferred over file date)"
                else:
                    result["selected_date"] = radarr_import["date"]
                    result["selected_source"] = radarr_import["source"] + " (digital too old)"
            elif radarr_import and radarr_import["source"] != "radarr:db.file.dateAdded":
                result["selected_date"] = radarr_import["date"]
                result["selected_source"] = radarr_import["source"]
            elif digital_release:
                result["selected_date"] = digital_release["date"]
                result["selected_source"] = digital_release["source"]
        else:  # digital_then_import
            result["priority_explanation"] = "1st: TMDB/OMDb digital release, 2nd: Radarr import history, 3rd: file mtime"
            if result["date_sources"].get("digital_release"):
                result["selected_date"] = result["date_sources"]["digital_release"]["date"]
                result["selected_source"] = result["date_sources"]["digital_release"]["source"]
            elif result["date_sources"].get("radarr_import"):
                result["selected_date"] = result["date_sources"]["radarr_import"]["date"]
                result["selected_source"] = result["date_sources"]["radarr_import"]["source"]
        
        # Show external API status
        result["external_apis"] = {
            "tmdb_enabled": movie_processor.external_clients.tmdb.enabled,
            "omdb_enabled": movie_processor.external_clients.omdb.enabled,
            "jellyseerr_enabled": movie_processor.external_clients.jellyseerr.enabled
        }
        
        return result
        
    except Exception as e:
        return {"error": str(e), "imdb_id": imdb_id}


async def debug_tmdb_lookup(imdb_id: str, dependencies: dict):
    """Debug TMDB API lookup for a specific movie"""
    movie_processor = dependencies["movie_processor"]
    
    try:
        if not imdb_id.startswith("tt"):
            imdb_id = f"tt{imdb_id}"
        
        result = {
            "imdb_id": imdb_id,
            "tmdb_api_enabled": movie_processor.external_clients.tmdb.enabled,
            "tmdb_api_key_configured": bool(movie_processor.external_clients.tmdb.api_key),
            "steps": {}
        }
        
        if not movie_processor.external_clients.tmdb.enabled:
            result["error"] = "TMDB API not enabled - check TMDB_API_KEY environment variable"
            return result
        
        # Step 1: Find movie by IMDb ID
        print(f"INFO: TMDB Debug: Looking up {imdb_id}")
        tmdb_movie = movie_processor.external_clients.tmdb.find_by_imdb(imdb_id)
        result["steps"]["1_find_by_imdb"] = {
            "found": bool(tmdb_movie),
            "tmdb_movie": tmdb_movie if tmdb_movie else None
        }
        
        if not tmdb_movie:
            result["error"] = f"Movie {imdb_id} not found in TMDB"
            return result
        
        tmdb_id = tmdb_movie.get("id")
        result["tmdb_id"] = tmdb_id
        
        # Step 2: Get release dates
        if tmdb_id:
            print(f"INFO: TMDB Debug: Getting release dates for TMDB ID {tmdb_id}")
            release_dates_result = movie_processor.external_clients.tmdb._get(f"/movie/{tmdb_id}/release_dates")
            result["steps"]["2_release_dates"] = {
                "raw_response": release_dates_result,
                "has_results": bool(release_dates_result and release_dates_result.get("results"))
            }
            
            # Step 3: Look for US digital releases
            if release_dates_result and release_dates_result.get("results"):
                us_releases = []
                for country_data in release_dates_result["results"]:
                    if country_data.get("iso_3166_1") == "US":
                        us_releases = country_data.get("release_dates", [])
                        break
                
                result["steps"]["3_us_releases"] = {
                    "found_us_data": bool(us_releases),
                    "us_releases": us_releases
                }
                
                # Step 4: Look for digital releases (type 4)
                digital_releases = [r for r in us_releases if r.get("type") == 4]
                result["steps"]["4_digital_releases"] = {
                    "digital_count": len(digital_releases),
                    "digital_releases": digital_releases
                }
        
        # Step 5: Test the full digital release function
        digital_date = movie_processor.external_clients.tmdb.get_digital_release_date(imdb_id)
        result["steps"]["5_final_result"] = {
            "digital_date": digital_date,
            "success": bool(digital_date)
        }
        
        return result
        
    except Exception as e:
        return {"error": str(e), "imdb_id": imdb_id, "traceback": str(e)}


# ---------------------------
# Database Cleanup Endpoints
# ---------------------------

async def delete_episode(imdb_id: str, season: int, episode: int, dependencies: dict):
    """Delete a specific episode from the database"""
    db = dependencies["db"]
    
    try:
        deleted = db.delete_episode(imdb_id, season, episode)
        
        if deleted:
            return {
                "success": True,
                "message": f"Deleted episode S{season:02d}E{episode:02d} from series {imdb_id}",
                "imdb_id": imdb_id,
                "season": season,
                "episode": episode
            }
        else:
            return {
                "success": False,
                "message": f"Episode S{season:02d}E{episode:02d} not found in series {imdb_id}",
                "imdb_id": imdb_id,
                "season": season,
                "episode": episode
            }
            
    except Exception as e:
        return {
            "success": False,
            "error": str(e),
            "imdb_id": imdb_id,
            "season": season,
            "episode": episode
        }


async def delete_series_episodes(imdb_id: str, dependencies: dict):
    """Delete all episodes for a series from the database"""
    db = dependencies["db"]
    
    try:
        deleted_count = db.delete_series_episodes(imdb_id)
        
        return {
            "success": True,
            "message": f"Deleted {deleted_count} episodes from series {imdb_id}",
            "imdb_id": imdb_id,
            "deleted_count": deleted_count
        }
            
    except Exception as e:
        return {
            "success": False,
            "error": str(e),
            "imdb_id": imdb_id
        }


async def delete_movie(imdb_id: str, dependencies: dict):
    """Delete a specific movie from the database"""
    db = dependencies["db"]
    
    try:
        deleted = db.delete_movie(imdb_id)
        
        if deleted:
            return {
                "success": True,
                "message": f"Deleted movie {imdb_id} from database",
                "imdb_id": imdb_id
            }
        else:
            return {
                "success": False,
                "message": f"Movie {imdb_id} not found in database",
                "imdb_id": imdb_id
            }
            
    except Exception as e:
        return {
            "success": False,
            "error": str(e),
            "imdb_id": imdb_id
        }


async def get_integration_key_status(dependencies: dict, reveal: bool = False):
    """Settings page: is a Doorman integration key currently set? reveal=true
    also returns the key itself — same "Show current key" convention as
    Doorman's own API key page and the existing Radarr/Sonarr instance
    wizard, which already show their saved keys back on request."""
    key = _current_integration_key()
    if reveal and key:
        return {"configured": True, "key": key}
    return {"configured": bool(key)}


async def set_integration_key(payload: IntegrationKeyRequest, dependencies: dict):
    """Settings page: set (payload.key non-empty), generate (payload.generate),
    or clear (both empty/false) the shared secret external routers present on
    POST /api/instance-migration. Takes effect immediately — nothing to
    restart."""
    if payload.generate:
        key = secrets.token_hex(24)
        upsert_env_file(_SECRETS_PATH, {_INTEGRATION_KEY_ENV: key})
        # The only response that ever carries the plaintext back — the
        # Settings page has to show it once so it can be copied into
        # Doorman's own config, since nothing re-displays it after this.
        return {"configured": True, "key": key}
    key = payload.key.strip()
    if key:
        upsert_env_file(_SECRETS_PATH, {_INTEGRATION_KEY_ENV: key})
        return {"configured": True}
    # Clearing: blank the value rather than removing the line, same
    # upsert_env_file mechanics as everything else that touches this file.
    upsert_env_file(_SECRETS_PATH, {_INTEGRATION_KEY_ENV: ""})
    return {"configured": False}


async def instance_migration(payload: InstanceMigrationRequest, dependencies: dict):
    """Move a tracked title from one instance to another in place — see
    core.database.migrate_movie_instance / migrate_series_instance. This is
    the merge primitive an external router (Doorman) calls after moving a
    title between two real Radarr/Sonarr instances behind it, so the
    destination's own next import doesn't look like a brand-new title and
    lose dateadded/watch history.
    """
    db = dependencies["db"]
    media_type = (payload.media_type or "").strip().lower()
    if media_type not in ("movie", "series"):
        raise HTTPException(status_code=400, detail="media_type must be 'movie' or 'series'")
    if not payload.imdb_id or not payload.from_instance or not payload.to_instance:
        raise HTTPException(status_code=400, detail="imdb_id, from_instance and to_instance are required")
    if payload.from_instance == payload.to_instance:
        raise HTTPException(status_code=400, detail="from_instance and to_instance must differ")

    try:
        if media_type == "movie":
            moved = db.migrate_movie_instance(
                payload.imdb_id, payload.from_instance, payload.to_instance, new_path=payload.new_path
            )
        else:
            episodes = [tuple(pair) for pair in payload.episodes] if payload.episodes else None
            moved = db.migrate_series_instance(
                payload.imdb_id, payload.from_instance, payload.to_instance,
                episodes=episodes, new_path=payload.new_path
            )
    except Exception as e:
        _log("ERROR", f"instance-migration failed for {payload.imdb_id} ({payload.from_instance} -> {payload.to_instance}): {e}")
        raise HTTPException(status_code=500, detail=str(e))

    if not moved:
        return {"moved": False, "reason": f"no {media_type} tracked for {payload.imdb_id} on instance {payload.from_instance}"}
    return {"moved": True}


def _media_type(value: str) -> str:
    media_type = (value or "").strip().lower()
    if media_type not in ("movie", "series"):
        raise HTTPException(status_code=400, detail="media_type must be 'movie' or 'series'")
    return media_type


def _parse_carried_date(value: str, what: str) -> datetime:
    from core.database import _as_utc_naive
    parsed = _as_utc_naive(value)
    if parsed is None:
        raise HTTPException(status_code=400, detail=f"unreadable dateadded for {what}: {value!r}")
    return parsed


async def query_dates(payload: DateQueryRequest, dependencies: dict):
    """The dates tracked for a title on one instance, under any of the given
    IMDb ids (oldest wins). Doorman reads this from the instance a title is
    leaving, before the move, to carry the dates to the new one."""
    db = dependencies["db"]
    media_type = _media_type(payload.media_type)
    ids = [i.strip() for i in payload.imdb_ids if i and i.strip()]
    if not payload.instance or not ids:
        raise HTTPException(status_code=400, detail="instance and imdb_ids are required")
    found = db.get_dates_for_instance(media_type, ids, payload.instance)
    if media_type == "movie":
        date = found["dateadded"]
        return {"dateadded": date.isoformat() if date else None}
    return {"episodes": [
        {"season": s, "episode": e, "dateadded": d.isoformat()}
        for (s, e), d in sorted(found["episodes"].items())
    ]}


async def carry_dates(payload: DateCarryRequest, dependencies: dict):
    """Give a title on its new instance the dates it had before a move; the
    older date always wins, so this is safe to send more than once."""
    db = dependencies["db"]
    media_type = _media_type(payload.media_type)
    if not payload.imdb_id or not payload.instance:
        raise HTTPException(status_code=400, detail="imdb_id and instance are required")
    try:
        if media_type == "movie":
            if not payload.dateadded:
                raise HTTPException(status_code=400, detail="dateadded is required for a movie")
            counts = db.carry_dates("movie", payload.imdb_id, payload.instance,
                                    dateadded=_parse_carried_date(payload.dateadded, payload.imdb_id),
                                    path=payload.path)
        else:
            episodes = [(e.season, e.episode, _parse_carried_date(e.dateadded, f"S{e.season:02d}E{e.episode:02d}"))
                        for e in (payload.episodes or [])]
            counts = db.carry_dates("series", payload.imdb_id, payload.instance, episodes=episodes, path=payload.path)
    except HTTPException:
        raise
    except Exception as e:
        _log("ERROR", f"date carry failed for {payload.imdb_id} on {payload.instance}: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    _log("INFO", f"Dates carried for {payload.imdb_id} on {payload.instance}: "
                 f"{counts['updated']} updated, {counts['created']} created, {counts['kept']} already older")
    return counts


async def resolve_duplicate_instance(payload: DuplicateResolveRequest, dependencies: dict):
    """Settings page's action on a listed duplicate: either drop
    other_instance's row outright (same underlying move as
    instance_migration, just invoked by someone already in Chronarr's own
    Settings page rather than an external router, so it isn't gated behind
    the Doorman integration key), or, with adopt_dates, backfill
    keep_instance's dates from other_instance's without touching which
    instance the title lives on."""
    db = dependencies["db"]
    media_type = (payload.media_type or "").strip().lower()
    if media_type not in ("movie", "series"):
        raise HTTPException(status_code=400, detail="media_type must be 'movie' or 'series'")
    if not payload.imdb_id or not payload.keep_instance or not payload.other_instance:
        raise HTTPException(status_code=400, detail="imdb_id, keep_instance and other_instance are required")
    if payload.keep_instance == payload.other_instance:
        raise HTTPException(status_code=400, detail="keep_instance and other_instance must differ")

    if not payload.adopt_dates:
        return await instance_migration(InstanceMigrationRequest(
            media_type=media_type, imdb_id=payload.imdb_id,
            from_instance=payload.other_instance, to_instance=payload.keep_instance,
        ), dependencies)

    try:
        if media_type == "movie":
            resolved = db.adopt_dates_movie(payload.imdb_id, payload.keep_instance, payload.other_instance)
        else:
            resolved = db.adopt_dates_series(payload.imdb_id, payload.keep_instance, payload.other_instance) is not None
    except Exception as e:
        _log("ERROR", f"adopt-dates failed for {payload.imdb_id} ({payload.other_instance} -> {payload.keep_instance}): {e}")
        raise HTTPException(status_code=500, detail=str(e))

    if not resolved:
        return {"resolved": False, "reason": f"no {media_type} tracked for {payload.imdb_id} on both instances"}
    return {"resolved": True}


async def list_duplicate_instances(dependencies: dict, media_type: str = "movie"):
    """Settings page: titles tracked under the same imdb_id on more than one
    instance — mostly titles moved by hand before migrate_*_instance existed
    to do this in place. See db.find_duplicate_movies/find_duplicate_series
    for how a genuine duplicate is told apart from a Doorman season split."""
    db = dependencies["db"]
    media_type = (media_type or "").strip().lower()
    if media_type not in ("movie", "series"):
        raise HTTPException(status_code=400, detail="media_type must be 'movie' or 'series'")
    groups = db.find_duplicate_movies() if media_type == "movie" else db.find_duplicate_series()
    return {"media_type": media_type, "duplicates": groups}


async def cleanup_orphaned_episodes(dependencies: dict):
    """Find and delete episodes that don't have corresponding video files"""
    db = dependencies["db"]
    
    try:
        deleted_episodes = db.delete_orphaned_episodes()
        
        return {
            "success": True,
            "message": f"Cleaned up {len(deleted_episodes)} orphaned episodes",
            "deleted_count": len(deleted_episodes),
            "deleted_episodes": deleted_episodes
        }
            
    except Exception as e:
        return {
            "success": False,
            "error": str(e),
            "message": "Failed to cleanup orphaned episodes"
        }


async def cleanup_orphaned_movies(dependencies: dict):
    """Find and delete movies that don't have corresponding video files"""
    db = dependencies["db"]
    
    try:
        deleted_movies = db.delete_orphaned_movies()
        
        return {
            "success": True,
            "message": f"Cleaned up {len(deleted_movies)} orphaned movies",
            "deleted_count": len(deleted_movies),
            "deleted_movies": deleted_movies
        }
            
    except Exception as e:
        return {
            "success": False,
            "error": str(e),
            "message": "Failed to cleanup orphaned movies"
        }


async def cleanup_orphaned_series(dependencies: dict):
    """Find and delete TV series that don't have corresponding directories"""
    db = dependencies["db"]

    try:
        deleted_series = db.delete_orphaned_series()

        return {
            "success": True,
            "message": f"Cleaned up {len(deleted_series)} orphaned TV series",
            "deleted_count": len(deleted_series),
            "deleted_series": deleted_series
        }

    except Exception as e:
        return {
            "success": False,
            "error": str(e),
            "message": "Failed to cleanup orphaned TV series"
        }


async def cleanup_orphaned_records_hybrid(request: OrphanedCleanupRequest, dependencies: dict):
    """
    Find and remove orphaned records using hybrid validation (database + filesystem)

    This performs a more comprehensive cleanup than the basic cleanup functions by:
    - Checking if media exists in Radarr/Sonarr databases
    - Checking if media files/folders exist on the filesystem
    - Only removing records that fail BOTH checks (hybrid approach)

    Args:
        request: OrphanedCleanupRequest with cleanup parameters
        dependencies: Application dependencies including database clients

    Returns:
        Comprehensive cleanup report with details of removed items
    """
    from utils.orphaned_cleanup import OrphanedRecordCleaner

    db = dependencies["db"]
    registry = dependencies.get("registry")

    try:
        # Initialize the cleaner — registry lets it resolve the right
        # Radarr/Sonarr client per row's own instance instead of a single
        # fixed client (the old radarr_db_client/sonarr_db_client keys were
        # never actually populated in dependencies, so check_database was
        # silently inert before this).
        cleaner = OrphanedRecordCleaner(
            chronarr_db=db,
            registry=registry
        )

        # Validate that we can perform the requested checks
        warnings = []
        if request.check_database:
            if not registry:
                warnings.append("Instance registry not available - database validation disabled")
            else:
                if request.check_movies and not registry.radarr_names:
                    warnings.append("No Radarr instances configured - movie database validation disabled")
                if request.check_series and not registry.sonarr_names:
                    warnings.append("No Sonarr instances configured - series database validation disabled")

        _log("INFO", f"Starting hybrid orphaned record cleanup (dry_run={request.dry_run})")

        # Perform the cleanup
        report = cleaner.cleanup_orphaned_records(
            check_movies=request.check_movies,
            check_series=request.check_series,
            check_filesystem=request.check_filesystem,
            check_database=request.check_database,
            dry_run=request.dry_run
        )

        # Add warnings to the report
        if warnings:
            report['warnings'] = warnings

        return {
            "success": True,
            "report": report,
            "message": f"Cleanup completed - {report['total_removed']} items {'would be ' if request.dry_run else ''}removed"
        }

    except Exception as e:
        _log("ERROR", f"Hybrid orphaned record cleanup failed: {e}")
        return {
            "success": False,
            "error": str(e),
            "message": "Failed to perform hybrid orphaned record cleanup"
        }


# Scheduled Cleanup CRUD Handlers

async def create_scheduled_cleanup(request: CreateScheduledCleanupRequest, dependencies: dict):
    """Create a new scheduled cleanup"""
    db = dependencies["db"]

    try:
        cleanup_id = db.create_scheduled_cleanup(
            name=request.name,
            description=request.description,
            cron_expression=request.cron_expression,
            check_movies=request.check_movies,
            check_series=request.check_series,
            check_filesystem=request.check_filesystem,
            check_database=request.check_database,
            enabled=request.enabled,
            created_by="api"
        )

        # Get the cleanup scheduler and add this schedule
        from scheduler.cleanup_scheduler import get_cleanup_scheduler
        scheduler = await get_cleanup_scheduler(dependencies)

        cleanup = db.get_scheduled_cleanup(cleanup_id)
        if cleanup and cleanup['enabled']:
            await scheduler.add_schedule(cleanup)

        return {
            "success": True,
            "cleanup_id": cleanup_id,
            "message": f"Scheduled cleanup '{request.name}' created successfully"
        }

    except Exception as e:
        _log("ERROR", f"Failed to create scheduled cleanup: {e}")
        return {
            "success": False,
            "error": str(e),
            "message": "Failed to create scheduled cleanup"
        }


async def get_scheduled_cleanups(dependencies: dict, enabled_only: bool = False):
    """Get all scheduled cleanups"""
    db = dependencies["db"]

    try:
        cleanups = db.get_scheduled_cleanups(enabled_only=enabled_only)

        return {
            "success": True,
            "cleanups": [dict(cleanup) for cleanup in cleanups],
            "count": len(cleanups)
        }

    except Exception as e:
        _log("ERROR", f"Failed to get scheduled cleanups: {e}")
        return {
            "success": False,
            "error": str(e),
            "message": "Failed to retrieve scheduled cleanups"
        }


async def get_scheduled_cleanup(cleanup_id: int, dependencies: dict):
    """Get a specific scheduled cleanup by ID"""
    db = dependencies["db"]

    try:
        cleanup = db.get_scheduled_cleanup(cleanup_id)

        if not cleanup:
            return {
                "success": False,
                "error": "Cleanup not found",
                "message": f"Scheduled cleanup {cleanup_id} not found"
            }

        return {
            "success": True,
            "cleanup": dict(cleanup)
        }

    except Exception as e:
        _log("ERROR", f"Failed to get scheduled cleanup {cleanup_id}: {e}")
        return {
            "success": False,
            "error": str(e),
            "message": f"Failed to retrieve scheduled cleanup {cleanup_id}"
        }


async def update_scheduled_cleanup(cleanup_id: int, request: UpdateScheduledCleanupRequest, dependencies: dict):
    """Update a scheduled cleanup"""
    db = dependencies["db"]

    try:
        success = db.update_scheduled_cleanup(
            cleanup_id=cleanup_id,
            name=request.name,
            description=request.description,
            cron_expression=request.cron_expression,
            check_movies=request.check_movies,
            check_series=request.check_series,
            check_filesystem=request.check_filesystem,
            check_database=request.check_database,
            enabled=request.enabled,
            updated_by="api"
        )

        if not success:
            return {
                "success": False,
                "message": f"Scheduled cleanup {cleanup_id} not found or no changes made"
            }

        # Update the scheduler
        from scheduler.cleanup_scheduler import get_cleanup_scheduler
        scheduler = await get_cleanup_scheduler(dependencies)

        cleanup = db.get_scheduled_cleanup(cleanup_id)
        if cleanup:
            await scheduler.update_schedule(cleanup)

        return {
            "success": True,
            "message": f"Scheduled cleanup {cleanup_id} updated successfully"
        }

    except Exception as e:
        _log("ERROR", f"Failed to update scheduled cleanup {cleanup_id}: {e}")
        return {
            "success": False,
            "error": str(e),
            "message": f"Failed to update scheduled cleanup {cleanup_id}"
        }


async def delete_scheduled_cleanup(cleanup_id: int, dependencies: dict):
    """Delete a scheduled cleanup"""
    db = dependencies["db"]

    try:
        # Remove from scheduler first
        from scheduler.cleanup_scheduler import get_cleanup_scheduler
        scheduler = await get_cleanup_scheduler(dependencies)
        await scheduler.remove_schedule(cleanup_id)

        # Delete from database
        success = db.delete_scheduled_cleanup(cleanup_id)

        if not success:
            return {
                "success": False,
                "message": f"Scheduled cleanup {cleanup_id} not found"
            }

        return {
            "success": True,
            "message": f"Scheduled cleanup {cleanup_id} deleted successfully"
        }

    except Exception as e:
        _log("ERROR", f"Failed to delete scheduled cleanup {cleanup_id}: {e}")
        return {
            "success": False,
            "error": str(e),
            "message": f"Failed to delete scheduled cleanup {cleanup_id}"
        }


async def trigger_scheduled_cleanup(cleanup_id: int, dependencies: dict):
    """Manually trigger a scheduled cleanup"""
    try:
        from scheduler.cleanup_scheduler import get_cleanup_scheduler
        scheduler = await get_cleanup_scheduler(dependencies)

        result = await scheduler.run_manual_cleanup(cleanup_id)
        return result

    except Exception as e:
        _log("ERROR", f"Failed to trigger scheduled cleanup {cleanup_id}: {e}")
        return {
            "success": False,
            "error": str(e),
            "message": f"Failed to trigger scheduled cleanup {cleanup_id}"
        }


async def get_cleanup_executions(dependencies: dict, schedule_id: int = None, limit: int = 50):
    """Get cleanup execution history"""
    db = dependencies["db"]

    try:
        executions = db.get_cleanup_executions(schedule_id=schedule_id, limit=limit)

        return {
            "success": True,
            "executions": [dict(execution) for execution in executions],
            "count": len(executions)
        }

    except Exception as e:
        _log("ERROR", f"Failed to get cleanup executions: {e}")
        return {
            "success": False,
            "error": str(e),
            "message": "Failed to retrieve cleanup executions"
        }


async def verify_nfo_sync(dependencies: dict, media_type: str = "both"):
    """Verify that database dates match NFO file contents"""
    db = dependencies["db"]
    nfo_manager = dependencies.get("nfo_manager")
    config = dependencies["config"]
    
    try:
        verification_results = {
            "movies": {"total": 0, "verified": 0, "missing_nfo": 0, "date_mismatch": 0, "empty_nfo": 0, "issues": []},
            "episodes": {"total": 0, "verified": 0, "missing_nfo": 0, "date_mismatch": 0, "empty_nfo": 0, "issues": []}
        }
        
        _log("DEBUG", f"NFO VERIFICATION STARTED: Checking {media_type}")
        
        # Verify Movies
        if media_type in ["both", "movies"]:
            print("📽️ Verifying movie NFO files...")
            
            # Get all movies from database
            with db.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT imdb_id, path, dateadded, released, source FROM movies WHERE has_video_file = true")
                movies = cursor.fetchall()
            
            verification_results["movies"]["total"] = len(movies)
            
            for movie in movies:
                imdb_id = movie['imdb_id']
                db_path = movie['path']
                db_dateadded = movie['dateadded']
                db_released = movie['released']
                db_source = movie['source']
                
                try:
                    from pathlib import Path
                    movie_path = Path(db_path)
                    nfo_path = movie_path / "movie.nfo"
                    
                    # Check if NFO exists
                    if not nfo_path.exists():
                        verification_results["movies"]["missing_nfo"] += 1
                        verification_results["movies"]["issues"].append({
                            "imdb_id": imdb_id,
                            "path": str(movie_path),
                            "issue": "missing_nfo",
                            "message": "NFO file does not exist"
                        })
                        continue
                    
                    # Check if NFO is empty
                    nfo_content = nfo_path.read_text(encoding='utf-8').strip()
                    if not nfo_content:
                        verification_results["movies"]["empty_nfo"] += 1
                        verification_results["movies"]["issues"].append({
                            "imdb_id": imdb_id,
                            "path": str(movie_path),
                            "issue": "empty_nfo",
                            "message": "NFO file exists but is empty"
                        })
                        continue
                    
                    # Extract Chronarr data from NFO (Phase 3: nfo_manager removed)
                    nfo_data = nfo_manager.extract_chronarr_dates_from_nfo(nfo_path) if nfo_manager else None

                    if not nfo_data:
                        verification_results["movies"]["date_mismatch"] += 1
                        verification_results["movies"]["issues"].append({
                            "imdb_id": imdb_id,
                            "path": str(movie_path),
                            "issue": "no_chronarr_data",
                            "message": "NFO exists but contains no Chronarr date information",
                            "db_dateadded": str(db_dateadded),
                            "db_source": db_source
                        })
                        continue
                    
                    # Compare dates
                    nfo_dateadded = nfo_data.get("dateadded")
                    nfo_source = nfo_data.get("source")
                    
                    # Convert database datetime to string for comparison
                    if hasattr(db_dateadded, 'isoformat'):
                        db_dateadded_str = db_dateadded.isoformat()
                    else:
                        db_dateadded_str = str(db_dateadded)
                    
                    # Check for date mismatch
                    if nfo_dateadded != db_dateadded_str or nfo_source != db_source:
                        verification_results["movies"]["date_mismatch"] += 1
                        verification_results["movies"]["issues"].append({
                            "imdb_id": imdb_id,
                            "path": str(movie_path),
                            "issue": "date_mismatch",
                            "message": "Database and NFO dates/sources don't match",
                            "db_dateadded": db_dateadded_str,
                            "db_source": db_source,
                            "nfo_dateadded": nfo_dateadded,
                            "nfo_source": nfo_source
                        })
                        continue
                    
                    # Everything matches
                    verification_results["movies"]["verified"] += 1
                    
                except Exception as e:
                    verification_results["movies"]["issues"].append({
                        "imdb_id": imdb_id,
                        "path": db_path,
                        "issue": "verification_error",
                        "message": f"Error during verification: {str(e)}"
                    })
        
        # Verify TV Episodes
        if media_type in ["both", "episodes"]:
            print("📺 Verifying TV episode NFO files...")
            
            # Get all episodes from database
            with db.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT imdb_id, season, episode, air_date, dateadded, source, video_path 
                    FROM episodes 
                    WHERE has_video_file = true 
                    ORDER BY imdb_id, season, episode
                """)
                episodes = cursor.fetchall()
            
            verification_results["episodes"]["total"] = len(episodes)
            
            for episode in episodes:
                imdb_id = episode['imdb_id']
                season = episode['season']
                episode_num = episode['episode']
                db_air_date = episode['air_date']
                db_dateadded = episode['dateadded']
                db_source = episode['source']
                video_path = episode['video_path']
                
                try:
                    from pathlib import Path
                    if video_path:
                        video_file = Path(video_path)
                        nfo_path = video_file.with_suffix('.nfo')
                    else:
                        # Construct expected path
                        for tv_path in config.tv_paths:
                            series_dirs = [d for d in tv_path.iterdir() if d.is_dir() and imdb_id in str(d)]
                            if series_dirs:
                                season_dir = series_dirs[0] / f"Season {season:02d}"
                                if season_dir.exists():
                                    episode_files = list(season_dir.glob(f"*S{season:02d}E{episode_num:02d}*.nfo"))
                                    if episode_files:
                                        nfo_path = episode_files[0]
                                        break
                        else:
                            continue
                    
                    # Check if NFO exists
                    if not nfo_path.exists():
                        verification_results["episodes"]["missing_nfo"] += 1
                        verification_results["episodes"]["issues"].append({
                            "imdb_id": imdb_id,
                            "episode": f"S{season:02d}E{episode_num:02d}",
                            "issue": "missing_nfo",
                            "message": "NFO file does not exist",
                            "expected_path": str(nfo_path)
                        })
                        continue
                    
                    # Check if NFO is empty
                    nfo_content = nfo_path.read_text(encoding='utf-8').strip()
                    if not nfo_content:
                        verification_results["episodes"]["empty_nfo"] += 1
                        verification_results["episodes"]["issues"].append({
                            "imdb_id": imdb_id,
                            "episode": f"S{season:02d}E{episode_num:02d}",
                            "issue": "empty_nfo",
                            "message": "NFO file exists but is empty",
                            "nfo_path": str(nfo_path)
                        })
                        continue
                    
                    # Extract Chronarr data from episode NFO (Phase 3: nfo_manager removed)
                    nfo_data = nfo_manager.extract_chronarr_dates_from_episode_nfo(nfo_path) if nfo_manager else None
                    
                    if not nfo_data:
                        verification_results["episodes"]["date_mismatch"] += 1
                        verification_results["episodes"]["issues"].append({
                            "imdb_id": imdb_id,
                            "episode": f"S{season:02d}E{episode_num:02d}",
                            "issue": "no_chronarr_data",
                            "message": "NFO exists but contains no Chronarr date information",
                            "db_dateadded": str(db_dateadded),
                            "db_source": db_source,
                            "nfo_path": str(nfo_path)
                        })
                        continue
                    
                    # Everything matches
                    verification_results["episodes"]["verified"] += 1
                    
                except Exception as e:
                    verification_results["episodes"]["issues"].append({
                        "imdb_id": imdb_id,
                        "episode": f"S{season:02d}E{episode_num:02d}",
                        "issue": "verification_error",
                        "message": f"Error during verification: {str(e)}"
                    })
        
        # Print summary
        if media_type in ["both", "movies"]:
            movies = verification_results["movies"]
            print(f"📽️ MOVIE VERIFICATION COMPLETE:")
            print(f"   Total Movies: {movies['total']}")
            print(f"   ✅ Verified: {movies['verified']}")
            print(f"   ❌ Missing NFO: {movies['missing_nfo']}")
            print(f"   📄 Empty NFO: {movies['empty_nfo']}")
            print(f"   🔄 Date Mismatch: {movies['date_mismatch']}")
        
        if media_type in ["both", "episodes"]:
            episodes = verification_results["episodes"]
            print(f"📺 EPISODE VERIFICATION COMPLETE:")
            print(f"   Total Episodes: {episodes['total']}")
            print(f"   ✅ Verified: {episodes['verified']}")
            print(f"   ❌ Missing NFO: {episodes['missing_nfo']}")
            print(f"   📄 Empty NFO: {episodes['empty_nfo']}")
            print(f"   🔄 Date Mismatch: {episodes['date_mismatch']}")
        
        return {
            "success": True,
            "message": f"NFO verification completed for {media_type}",
            "results": verification_results
        }
        
    except Exception as e:
        return {
            "success": False,
            "error": str(e),
            "message": "Failed to verify NFO files"
        }


async def fix_nfo_sync_issues(dependencies: dict, media_type: str = "both"):
    """Fix NFO sync issues by regenerating NFO files from database data"""
    db = dependencies["db"]
    nfo_manager = dependencies.get("nfo_manager")
    config = dependencies["config"]
    
    try:
        # First run verification to identify issues
        verification_result = await verify_nfo_sync(dependencies, media_type)
        if not verification_result["success"]:
            return verification_result
        
        results = verification_result["results"]
        fix_results = {
            "movies": {"fixed": 0, "failed": 0, "errors": []},
            "episodes": {"fixed": 0, "failed": 0, "errors": []}
        }
        
        print(f"🔧 NFO FIX STARTED: Regenerating NFO files for {media_type}")
        
        # Fix Movies
        if media_type in ["both", "movies"]:
            print("📽️ Fixing movie NFO files...")
            
            for issue in results["movies"]["issues"]:
                if issue["issue"] in ["empty_nfo", "no_chronarr_data", "date_mismatch"]:
                    imdb_id = issue["imdb_id"]
                    movie_path = issue["path"]
                    
                    try:
                        # Get movie data from database
                        movie_data = db.get_movie_dates(imdb_id)
                        if not movie_data:
                            fix_results["movies"]["errors"].append(f"No database data for {imdb_id}")
                            fix_results["movies"]["failed"] += 1
                            continue
                        
                        dateadded = movie_data.get("dateadded")
                        released = movie_data.get("released")
                        source = movie_data.get("source")
                        
                        # Convert datetime to string if needed
                        if hasattr(dateadded, 'isoformat'):
                            dateadded = dateadded.isoformat()
                        if released and hasattr(released, 'isoformat'):
                            released = released.isoformat()
                        
                        # Regenerate NFO file
                        from pathlib import Path
                        movie_path_obj = Path(movie_path)
                        
                        if config.manage_nfo and nfo_manager:
                            nfo_manager.create_movie_nfo(
                                movie_path_obj, imdb_id, dateadded, released, source, config.lock_metadata
                            )
                            print(f"✅ Fixed NFO for {imdb_id}: {movie_path}")
                            fix_results["movies"]["fixed"] += 1
                        else:
                            fix_results["movies"]["errors"].append(f"NFO management unavailable - cannot fix {imdb_id}")
                            fix_results["movies"]["failed"] += 1
                        
                    except Exception as e:
                        fix_results["movies"]["errors"].append(f"Error fixing {imdb_id}: {str(e)}")
                        fix_results["movies"]["failed"] += 1
        
        # Fix Episodes
        if media_type in ["both", "episodes"]:
            print("📺 Fixing TV episode NFO files...")
            
            for issue in results["episodes"]["issues"]:
                if issue["issue"] in ["empty_nfo", "no_chronarr_data", "date_mismatch"]:
                    imdb_id = issue["imdb_id"]
                    episode_str = issue["episode"]
                    
                    try:
                        # Parse season/episode from string like "S01E05"
                        import re
                        match = re.match(r'S(\d+)E(\d+)', episode_str)
                        if not match:
                            continue
                        
                        season = int(match.group(1))
                        episode_num = int(match.group(2))
                        
                        # Get episode data from database
                        episode_data = db.get_episode_date(imdb_id, season, episode_num)
                        if not episode_data:
                            fix_results["episodes"]["errors"].append(f"No database data for {episode_str}")
                            fix_results["episodes"]["failed"] += 1
                            continue
                        
                        air_date = episode_data.get("air_date")
                        dateadded = episode_data.get("dateadded")
                        source = episode_data.get("source")
                        video_path = episode_data.get("video_path")
                        
                        # Convert datetime to string if needed
                        if hasattr(air_date, 'isoformat'):
                            air_date = air_date.isoformat()
                        if hasattr(dateadded, 'isoformat'):
                            dateadded = dateadded.isoformat()
                        
                        # Find the episode file
                        from pathlib import Path
                        if video_path:
                            episode_file = Path(video_path)
                        else:
                            # Try to find it by scanning
                            episode_file = None
                            for tv_path in config.tv_paths:
                                series_dirs = [d for d in tv_path.iterdir() if d.is_dir() and imdb_id in str(d)]
                                if series_dirs:
                                    season_dir = series_dirs[0] / f"Season {season:02d}"
                                    if season_dir.exists():
                                        video_files = list(season_dir.glob(f"*S{season:02d}E{episode_num:02d}*.mkv")) + \
                                                    list(season_dir.glob(f"*S{season:02d}E{episode_num:02d}*.mp4")) + \
                                                    list(season_dir.glob(f"*S{season:02d}E{episode_num:02d}*.avi"))
                                        if video_files:
                                            episode_file = video_files[0]
                                            break
                        
                        if not episode_file or not episode_file.exists():
                            fix_results["episodes"]["errors"].append(f"Cannot find video file for {episode_str}")
                            fix_results["episodes"]["failed"] += 1
                            continue
                        
                        # Regenerate NFO file
                        if config.manage_nfo and nfo_manager:
                            nfo_manager.create_episode_nfo(
                                episode_file, imdb_id, season, episode_num, air_date, dateadded, source, config.lock_metadata
                            )
                            print(f"✅ Fixed NFO for {episode_str}: {episode_file}")
                            fix_results["episodes"]["fixed"] += 1
                        else:
                            fix_results["episodes"]["errors"].append(f"NFO management unavailable - cannot fix {episode_str}")
                            fix_results["episodes"]["failed"] += 1
                        
                    except Exception as e:
                        fix_results["episodes"]["errors"].append(f"Error fixing {episode_str}: {str(e)}")
                        fix_results["episodes"]["failed"] += 1
        
        # Print summary
        movies = fix_results["movies"]
        episodes = fix_results["episodes"]
        
        print(f"🔧 NFO FIX COMPLETED:")
        if media_type in ["both", "movies"]:
            print(f"   📽️ Movies: {movies['fixed']} fixed, {movies['failed']} failed")
        if media_type in ["both", "episodes"]:
            print(f"   📺 Episodes: {episodes['fixed']} fixed, {episodes['failed']} failed")
        
        return {
            "success": True,
            "message": f"NFO fix completed for {media_type}",
            "fix_results": fix_results,
            "original_verification": results
        }
        
    except Exception as e:
        return {
            "success": False,
            "error": str(e),
            "message": "Failed to fix NFO sync issues"
        }


async def backfill_movie_release_dates(dependencies: dict):
    """Backfill missing release dates for existing movies"""
    db = dependencies["db"]
    movie_processor = dependencies["movie_processor"]
    
    try:
        # Get all movies with missing release dates
        with db.get_connection() as conn:
            cursor = conn.cursor()
            
            # Find movies where released is NULL but source suggests we found a release date
            query = """
                SELECT imdb_id, path, dateadded, source 
                FROM movies 
                WHERE released IS NULL 
                AND (source LIKE '%tmdb%' OR source LIKE '%omdb%' OR source LIKE '%premiered%')
                ORDER BY last_updated DESC
            """
            cursor.execute(query)
            movies_to_backfill = cursor.fetchall()
        
        if not movies_to_backfill:
            return {
                "success": True,
                "message": "No movies found that need release date backfill",
                "movies_processed": 0,
                "movies_updated": 0
            }
        
        processed_count = 0
        updated_count = 0
        
        print(f"🔄 BACKFILL STARTED: Found {len(movies_to_backfill)} movies needing release date backfill")
        
        for movie in movies_to_backfill:
            imdb_id = movie['imdb_id']
            source = movie['source']
            
            try:
                _log("DEBUG", f"Processing {imdb_id} (source: {source})")
                
                # Try to get release date based on the source
                release_date = None
                
                if 'tmdb' in source or 'omdb' in source:
                    # Re-fetch digital release date
                    digital_date, _ = movie_processor._get_digital_release_date(imdb_id)
                    if digital_date:
                        release_date = digital_date
                        print(f"✅ Found release date for {imdb_id}: {release_date}")
                    else:
                        print(f"⚠️ Could not re-fetch release date for {imdb_id}")
                
                elif 'premiered' in source:
                    # Use the dateadded as the release date for premiered sources
                    release_date = movie['dateadded']
                    if hasattr(release_date, 'isoformat'):
                        release_date = release_date.isoformat()
                    print(f"✅ Using premiered date for {imdb_id}: {release_date}")
                
                # Update the database if we found a release date
                if release_date:
                    db.upsert_movie_dates(imdb_id, release_date, movie['dateadded'], source, True)
                    updated_count += 1
                    print(f"📝 Updated release date for {imdb_id}")
                
                processed_count += 1
                
                # Small delay to avoid overwhelming APIs
                import time
                time.sleep(0.1)
                
            except Exception as e:
                print(f"❌ Error processing {imdb_id}: {e}")
                processed_count += 1
                continue
        
        print(f"✅ BACKFILL COMPLETED: Processed {processed_count} movies, updated {updated_count} with release dates")
        
        return {
            "success": True,
            "message": f"Backfill completed: processed {processed_count} movies, updated {updated_count} with release dates",
            "movies_processed": processed_count,
            "movies_updated": updated_count,
            "movies_found": len(movies_to_backfill)
        }
        
    except Exception as e:
        return {
            "success": False,
            "error": str(e),
            "message": "Failed to backfill movie release dates"
        }


# ---------------------------
# Scan Status Functions
# ---------------------------

async def get_scan_status():
    """Get detailed scan status with progress information"""
    global scan_status
    
    if not scan_status["scanning"]:
        return {"scanning": False, "message": "No active scan"}
    
    # Calculate elapsed time
    from datetime import datetime
    if scan_status["start_time"]:
        elapsed_seconds = int((datetime.now() - scan_status["start_time"]).total_seconds())
        if elapsed_seconds >= 60:
            minutes = elapsed_seconds // 60
            seconds = elapsed_seconds % 60
            elapsed_str = f"{minutes}m {seconds}s"
        else:
            elapsed_str = f"{elapsed_seconds}s"
    else:
        elapsed_str = "unknown"
    
    # Build detailed status message
    if scan_status["current_operation"] == "tv":
        if scan_status["tv_series_total"] > 0:
            message = f"Processing TV series ({scan_status['tv_series_processed']}/{scan_status['tv_series_total']}) - {elapsed_str} elapsed"
        else:
            message = f"Processed {scan_status['tv_series_processed']} TV series - {elapsed_str} elapsed"
    elif scan_status["current_operation"] == "movies":
        if scan_status["movies_total"] > 0:
            message = f"Processing movies ({scan_status['movies_processed']}/{scan_status['movies_total']}) - {elapsed_str} elapsed"
        else:
            message = f"Processed {scan_status['movies_processed']} movies - {elapsed_str} elapsed"
    else:
        message = f"Scan in progress - {elapsed_str} elapsed"
    
    # Add current item if available
    if scan_status["current_item"]:
        message += f" | Current: {scan_status['current_item']}"
    
    return {
        "scanning": True,
        "message": message,
        "scan_type": scan_status["scan_type"],
        "scan_mode": scan_status["scan_mode"],
        "elapsed_seconds": elapsed_seconds if scan_status["start_time"] else 0,
        "current_operation": scan_status["current_operation"],
        "tv_series_processed": scan_status["tv_series_processed"],
        "tv_series_total": scan_status["tv_series_total"],
        "tv_series_skipped": scan_status["tv_series_skipped"],
        "movies_processed": scan_status["movies_processed"],
        "movies_total": scan_status["movies_total"],
        "movies_skipped": scan_status["movies_skipped"],
        "current_item": scan_status["current_item"]
    }

def update_scan_status(operation=None, current_item=None, **kwargs):
    """Update scan status with new progress information"""
    global scan_status
    
    if operation:
        scan_status["current_operation"] = operation
    if current_item:
        scan_status["current_item"] = current_item
    
    # Update counters
    for key, value in kwargs.items():
        if key in scan_status:
            scan_status[key] = value
    
    scan_status["last_update"] = datetime.now()

def start_scan_tracking(scan_type, scan_mode):
    """Initialize scan tracking"""
    global scan_status
    
    scan_status.update({
        "scanning": True,
        "scan_type": scan_type,
        "scan_mode": scan_mode,
        "start_time": datetime.now(),
        "current_operation": None,
        "tv_series_processed": 0,
        "tv_series_total": 0,
        "tv_series_skipped": 0,
        "movies_processed": 0,
        "movies_total": 0,
        "movies_skipped": 0,
        "current_item": None,
        "last_update": datetime.now()
    })

def stop_scan_tracking():
    """Stop scan tracking"""
    global scan_status
    
    scan_status.update({
        "scanning": False,
        "scan_type": None,
        "scan_mode": None,
        "start_time": None,
        "current_operation": None,
        "current_item": None
    })

# ---------------------------
# Route Registration
# ---------------------------

async def update_episode_nfo(imdb_id: str, season: int, episode: int, request: Request, dependencies: dict):
    """Update NFO file for a specific episode with new dateadded"""
    try:
        # Get request data
        payload = await request.json()
        dateadded = payload.get('dateadded')
        source = payload.get('source', 'manual')
        aired = payload.get('aired')
        
        # Get dependencies
        config = dependencies["config"]
        nfo_manager = dependencies.get("nfo_manager")
        
        if not config.manage_nfo:
            return {"success": False, "message": "NFO management is disabled"}
        
        # Find the series directory based on IMDb ID
        series_path = None
        for tv_path in config.tv_paths:
            for series_dir in Path(tv_path).iterdir():
                if series_dir.is_dir() and imdb_id.lower() in series_dir.name.lower():
                    series_path = series_dir
                    break
            if series_path:
                break
        
        if not series_path:
            return {"success": False, "message": f"Series directory not found for {imdb_id}"}
        
        # Get season directory
        season_dir = series_path / config.get_season_dir_name(season)
        if not season_dir.exists():
            return {"success": False, "message": f"Season directory not found: {season_dir}"}
        
        # Update NFO file (Phase 3: nfo_manager removed)
        if not nfo_manager:
            return {"success": False, "message": "NFO management unavailable (Phase 3: removed)"}

        nfo_manager.create_episode_nfo(
            season_dir=season_dir,
            season_num=season,
            episode_num=episode,
            aired=aired,
            dateadded=dateadded,
            source=source,
            lock_metadata=config.lock_metadata
        )

        print(f"✅ Updated NFO file for {imdb_id} S{season:02d}E{episode:02d}")
        return {"success": True, "message": f"NFO file updated for {imdb_id} S{season:02d}E{episode:02d}"}
        
    except Exception as e:
        print(f"❌ Error updating NFO file for {imdb_id} S{season:02d}E{episode:02d}: {e}")
        return {"success": False, "message": f"Failed to update NFO file: {str(e)}"}


# ---------------------------
# Emby Plugin Lookup Functions
# ---------------------------

async def lookup_episode(imdb_id: str, season: int, episode: int, dependencies: dict, instance: str = None):
    """
    Lookup episode dateadded from Chronarr database for Emby plugin integration

    Returns dateadded information if found, or null if not available.
    Used by Emby plugin to populate missing dateadded elements in NFO files.

    The plugin's request has no concept of instance (it predates multi-instance
    support) — when instance isn't given, search across every instance sharing
    this imdb_id/season/episode instead of silently defaulting to 'sonarr' only,
    which would miss any row that exists solely under a named instance.
    """
    try:
        _log("DEBUG", f"Episode lookup called for {imdb_id} S{season:02d}E{episode:02d} (instance: {instance or 'any'})")

        db = dependencies.get("db")
        if not db:
            print(f"ERROR: Database not available in dependencies")
            raise HTTPException(status_code=500, detail="Database not available")

        # Normalize IMDb ID (ensure tt prefix)
        if not imdb_id.startswith('tt'):
            imdb_id = f"tt{imdb_id}"

        _log("DEBUG", f"Querying database for episode {imdb_id} S{season:02d}E{episode:02d}")

        # Query database for episode
        if instance:
            result = db.get_episode_date(imdb_id, season, episode, instance)
        else:
            result = db.get_episode_date_any_instance(imdb_id, season, episode)

        _log("DEBUG", f"Database query result: {result}")
        
        if result and result.get('dateadded'):
            # Format response for Emby plugin
            dateadded = result['dateadded']

            # Convert datetime to ISO string if needed
            if hasattr(dateadded, 'isoformat'):
                dateadded_str = dateadded.isoformat()
            else:
                dateadded_str = str(dateadded)

            # NOTE: Auto-fix functionality removed - just return database data

            # One INFO line per lookup — same convention as the webhook
            # handlers ("Received Sonarr webhook..."). The DEBUG lines above
            # are silent by default now (LOG_LEVEL=INFO), so without this,
            # a plugin scan (scheduled full-library or single-item) never
            # showed up on Chronarr's side at all, only in Emby/Jellyfin's
            # own log — there was no INFO-level line on a normal lookup,
            # only on an outright error. Title comes from the series row
            # (episodes has no title column of its own); clearing the miss
            # record here means a show that resolves later drops off the
            # Unresolved Lookups page on its own.
            series_title = db.get_series_title_any_instance(imdb_id)
            db.clear_lookup_miss(imdb_id, 'episode', season, episode)
            title_part = f'"{series_title}" ' if series_title else ''
            _log("INFO", f"Plugin lookup: episode {title_part}({imdb_id}) S{season:02d}E{episode:02d} -> found (source={result.get('source', 'database')})")

            return {
                "found": True,
                "imdb_id": imdb_id,
                "season": season,
                "episode": episode,
                "dateadded": dateadded_str,
                "source": result.get('source', 'database'),
                "air_date": result.get('air_date') if result.get('air_date') else None,
                "instance": result.get('instance'),
                "auto_fixed": False  # Auto-fix functionality disabled
            }
        else:
            # Not found — see lookup_movie() for why this distinguishes "no
            # episode row at all" from "row exists, no resolved date yet".
            # A series row can exist (with a title) even when this
            # particular episode row doesn't, so the title lookup is
            # independent of whether `result` itself is set.
            series_title = db.get_series_title_any_instance(imdb_id)
            reason, reason_desc = ('no_resolved_date', 'in DB, no resolved date yet') if result \
                else ('no_db_record', 'no episode record' if series_title else 'no DB record')

            db.record_lookup_miss(
                imdb_id, 'episode', reason, instance=instance, title=series_title,
                season=season, episode=episode
            )

            title_part = f'"{series_title}" ' if series_title else ''
            _log("INFO", f"Plugin lookup: episode {title_part}({imdb_id}) S{season:02d}E{episode:02d} -> not found ({reason_desc})")
            return {
                "found": False,
                "imdb_id": imdb_id,
                "season": season,
                "episode": episode,
                "dateadded": None,
                "source": None,
                "air_date": None
            }

    except Exception as e:
        _log("ERROR", f"Episode lookup failed for {imdb_id} S{season:02d}E{episode:02d}: {e}")
        raise HTTPException(status_code=500, detail=f"Episode lookup failed: {str(e)}")


def extract_title_and_year_from_path(nfo_path: str) -> tuple:
    """
    Extract movie title and year from NFO file path
    Examples:
    - "/path/Scream (1996)/movie.nfo" -> ("Scream", "1996")
    - "/path/Witchboard (2025)/movie.nfo" -> ("Witchboard", "2025") 
    - "/path/The Conjuring 2 (2016) [tt3065204]/movie.nfo" -> ("The Conjuring 2", "2016")
    """
    import re
    from pathlib import Path
    
    # Get the directory name (movie folder)
    dir_name = Path(nfo_path).parent.name
    
    # Pattern to extract title and year: "Title (YYYY)" 
    pattern = r'^(.+?)\s*\((\d{4})\)'
    match = re.search(pattern, dir_name)
    
    if match:
        title = match.group(1).strip()
        year = match.group(2)
        return title, year
    
    # Fallback: try to find year anywhere in the path
    year_pattern = r'\((\d{4})\)'
    year_match = re.search(year_pattern, dir_name)
    year = year_match.group(1) if year_match else None
    
    # Remove any [imdb-*] or [tt*] patterns and year patterns
    clean_title = re.sub(r'\s*\[\s*(?:imdb-)?tt\d+\s*\]', '', dir_name)
    clean_title = re.sub(r'\s*\(\d{4}\)', '', clean_title)
    clean_title = clean_title.strip()
    
    return clean_title, year


async def lookup_movie_comprehensive(nfo_path: str, dependencies: dict):
    """
    Comprehensive movie lookup that tries multiple methods:
    1. Extract IMDb ID from path/NFO -> lookup by IMDb
    2. Extract title/year from path -> lookup by title  
    3. Extract title only -> fuzzy lookup
    """
    try:
        _log("DEBUG", f"Comprehensive movie lookup for: {nfo_path}")
        
        # First try to extract IMDb ID from path
        from utils.nfo_patterns import extract_imdb_id_from_text
        imdb_id = extract_imdb_id_from_text(nfo_path)
        
        if imdb_id:
            _log("DEBUG", f"Found IMDb ID in path: {imdb_id}")
            result = await lookup_movie(imdb_id, dependencies)
            if result.get("found"):
                result["lookup_method"] = "imdb_from_path"
                return result
        
        # If IMDb lookup failed, try title-based lookup
        title, year = extract_title_and_year_from_path(nfo_path)
        _log("DEBUG", f"Extracted title: '{title}', year: '{year}' from path")
        
        if title:
            result = await lookup_movie_by_title(title, year, dependencies)
            if result.get("found"):
                return result
        
        # All methods failed
        return {
            "found": False,
            "nfo_path": nfo_path,
            "extracted_title": title,
            "extracted_year": year,
            "extracted_imdb": imdb_id,
            "lookup_method": "comprehensive_failed"
        }
        
    except Exception as e:
        _log("ERROR", f"Comprehensive movie lookup failed for {nfo_path}: {e}")
        return {
            "found": False,
            "error": str(e),
            "lookup_method": "comprehensive_error"
        }


async def lookup_movie_by_title(title: str, year: str, dependencies: dict):
    """
    Lookup movie by title and year when IMDb ID is not available
    
    This is a fallback for when Radarr overwrites NFO files and IMDb IDs are lost.
    """
    try:
        db = dependencies.get("db")
        if not db:
            raise HTTPException(status_code=500, detail="Database not available")
        
        _log("DEBUG", f"Movie lookup by title: '{title}' year: '{year}'")
        
        # Clean up the title (remove common brackets, extra spaces)
        clean_title = title.strip()
        
        # Search database by title pattern matching
        with db.get_connection() as conn:
            cursor = conn.cursor()
            
            # Try exact title match first
            if year:
                cursor.execute("""
                    SELECT * FROM movies 
                    WHERE LOWER(title) = LOWER(%s) AND released::text LIKE %s
                    ORDER BY dateadded DESC
                    LIMIT 1
                """, (clean_title, f"{year}%"))
            else:
                cursor.execute("""
                    SELECT * FROM movies 
                    WHERE LOWER(title) = LOWER(%s)
                    ORDER BY dateadded DESC
                    LIMIT 1
                """, (clean_title,))
            
            row = cursor.fetchone()
            
            # If exact match fails, try fuzzy matching
            if not row:
                _log("DEBUG", f"Exact match failed, trying fuzzy match for '{clean_title}'")
                
                if year:
                    cursor.execute("""
                        SELECT * FROM movies 
                        WHERE LOWER(title) LIKE LOWER(%s) AND released::text LIKE %s
                        ORDER BY dateadded DESC
                        LIMIT 1
                    """, (f"%{clean_title}%", f"{year}%"))
                else:
                    cursor.execute("""
                        SELECT * FROM movies 
                        WHERE LOWER(title) LIKE LOWER(%s)
                        ORDER BY dateadded DESC
                        LIMIT 1
                    """, (f"%{clean_title}%",))
                
                row = cursor.fetchone()
            
            if row:
                result = dict(row)
                _log("DEBUG", f"Found movie by title search: {result}")
                
                if result.get('dateadded'):
                    dateadded = result['dateadded']
                    if hasattr(dateadded, 'isoformat'):
                        dateadded_str = dateadded.isoformat()
                    else:
                        dateadded_str = str(dateadded)
                    
                    return {
                        "found": True,
                        "imdb_id": result.get('imdb_id'),
                        "title": result.get('title'),
                        "dateadded": dateadded_str,
                        "source": result.get('source', 'database'),
                        "released": result.get('released') if result.get('released') else None,
                        "lookup_method": "title_search"
                    }
            
            _log("DEBUG", f"No movie found for title '{clean_title}' year '{year}'")
            return {
                "found": False,
                "title": clean_title,
                "year": year,
                "lookup_method": "title_search"
            }
            
    except Exception as e:
        _log("ERROR", f"Movie title lookup failed: {e}")
        raise HTTPException(status_code=500, detail=f"Movie title lookup failed: {str(e)}")


def _movie_title_from_result(result: Optional[dict]) -> Optional[str]:
    """Best-effort title for a movies-table row for plugin-lookup logging.

    movies.title is only ever set once a title has come back from the
    date-resolution pipeline (upsert_movie_dates) — a row created by the
    bare upsert_movie() path (e.g. still waiting on a date) can have a real
    path but a NULL title. Same situation as episodes/series — fall back to
    parsing it out of the directory name rather than showing nothing.
    """
    if not result:
        return None
    title = result.get('title')
    if title:
        return title
    path = result.get('path')
    if not path or path == 'unknown':
        return None
    from utils.file_utils import extract_title_from_directory_name
    return extract_title_from_directory_name(Path(path).name)


async def lookup_movie(imdb_id: str, dependencies: dict, instance: str = None):
    """
    Lookup movie dateadded from Chronarr database for Emby plugin integration

    Returns dateadded information if found, or null if not available.
    Used by Emby plugin to populate missing dateadded elements in NFO files.

    See lookup_episode() for why instance is optional and how it's resolved
    when the caller (the plugin, which predates multi-instance) doesn't send one.
    """
    try:
        db = dependencies.get("db")
        if not db:
            raise HTTPException(status_code=500, detail="Database not available")

        _log("DEBUG", f"Movie lookup called for IMDb ID: {imdb_id} (instance: {instance or 'any'})")

        # Normalize IMDb ID (ensure tt prefix)
        if not imdb_id.startswith('tt'):
            imdb_id = f"tt{imdb_id}"

        _log("DEBUG", f"Normalized IMDb ID: {imdb_id}")

        # Query database for movie
        result = db.get_movie_dates(imdb_id, instance) if instance else db.get_movie_dates_any_instance(imdb_id)
        _log("DEBUG", f"Movie lookup for {imdb_id}: database result = {result}")
        
        # If not found, let's see what movies we DO have in the database
        if not result:
            _log("DEBUG", f"Movie {imdb_id} not found, checking what movies exist in database...")
            with db.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT imdb_id, title FROM movies ORDER BY dateadded DESC LIMIT 10")
                recent_movies = cursor.fetchall()
                _log("DEBUG", f"Recent movies in database: {[dict(row) for row in recent_movies]}")
        
        if result and result.get('dateadded'):
            # Format response for Emby plugin
            dateadded = result['dateadded']

            # Convert datetime to ISO string if needed
            if hasattr(dateadded, 'isoformat'):
                dateadded_str = dateadded.isoformat()
            else:
                dateadded_str = str(dateadded)

            # NOTE: Auto-fix functionality removed - just return database data

            # One INFO line per lookup — see lookup_episode() for why this is
            # needed: the DEBUG lines above are silent by default now
            # (LOG_LEVEL=INFO), so a plugin scan never showed up on
            # Chronarr's side at all, only in Emby/Jellyfin's own log.
            # Title makes the line useful without cross-referencing the ID
            # by hand; clearing any stale miss record means a title that
            # later resolves drops off the Unresolved Lookups page on its
            # own instead of sitting there claiming it's still broken.
            movie_title = _movie_title_from_result(result)
            db.clear_lookup_miss(imdb_id, 'movie')
            title_part = f'"{movie_title}" ' if movie_title else ''
            _log("INFO", f"Plugin lookup: movie {title_part}({imdb_id}) -> found (source={result.get('source', 'database')})")

            return {
                "found": True,
                "imdb_id": imdb_id,
                "dateadded": dateadded_str,
                "source": result.get('source', 'database'),
                "released": result.get('released') if result.get('released') else None,
                "instance": result.get('instance'),
                "auto_fixed": False  # Auto-fix functionality disabled
            }
        else:
            # Not found — but "not found" means two very different things, and
            # collapsing them into one log line made it impossible to tell
            # which one you're looking at without going and checking the DB
            # by hand. `result` is the movie row (if any) from the
            # get_movie_dates* call above, just without a usable dateadded.
            if result:
                reason, reason_desc = 'no_resolved_date', 'in DB, no resolved date yet'
                movie_title = _movie_title_from_result(result)
            else:
                reason, reason_desc = 'no_db_record', 'no DB record'
                movie_title = None

            db.record_lookup_miss(imdb_id, 'movie', reason, instance=instance, title=movie_title)

            title_part = f'"{movie_title}" ' if movie_title else ''
            _log("INFO", f"Plugin lookup: movie {title_part}({imdb_id}) -> not found ({reason_desc})")
            return {
                "found": False,
                "imdb_id": imdb_id,
                "dateadded": None,
                "source": None,
                "released": None
            }

    except Exception as e:
        _log("ERROR", f"Movie lookup failed for {imdb_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Movie lookup failed: {str(e)}")


# Populate Database — runs in a separate OS process (not an asyncio background
# task) so a large populate doesn't block this container's event loop, and
# writes its status to a file both this process and the worker process can
# see. Moved here from chronarr-web (2026-09-15): it was previously running
# entirely inside the web container, which has no LOG_DIR volume mount, so
# every _log() call DatabasePopulator makes went to a path invisible on the
# host and lost on restart — docker logs showed it live (print() doesn't care
# about mounts) but chronarr.log itself never got it. This container is the
# one with the log volume, so this is where the actual work belongs; web now
# proxies to here the same way it already does for /manual/scan.
POPULATE_STATUS_FILE = os.path.join(tempfile.gettempdir(), "chronarr_populate_status.json")
_populate_process = None


def _populate_worker_process(media_type: str, status_file: str, instance: str = "all"):
    """
    Worker process that runs database population in complete isolation.
    Runs in a separate process - keeps this container's API responsive.
    """
    import os
    import sys
    import json
    from datetime import datetime

    # Add parent directory to path for imports
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

    def update_status(status_data):
        """Write status to file for main process to read"""
        try:
            with open(status_file, 'w') as f:
                json.dump(status_data, f)
        except Exception as e:
            print(f"ERROR: Failed to update status file: {e}")

    # Initialize status
    status = {
        "running": True,
        "media_type": media_type,
        "instance": instance,
        "start_time": datetime.now().isoformat(),
        "movies": {"status": "pending", "stats": None},
        "tv": {"status": "pending", "stats": None},
        "completed": False,
        "error": None
    }
    update_status(status)

    try:
        # Import here (inside process) to avoid pickling issues
        from core.database import ChronarrDatabase
        from core.database_populator import DatabasePopulator
        from config.settings import config

        db = ChronarrDatabase(config)

        def _merge_movie_stats(all_stats):
            merged = {'total': 0, 'added': 0, 'updated': 0, 'skipped': 0, 'errors': 0,
                      'duration': 0.0, 'skipped_items': [], 'added_items': []}
            for inst_name, s in all_stats:
                for k in ('total', 'added', 'updated', 'skipped', 'errors'):
                    merged[k] += s.get(k, 0)
                merged['duration'] += s.get('duration', 0.0)
                merged['skipped_items'].extend(s.get('skipped_items', []))
                merged['added_items'].extend(s.get('added_items', []))
            return merged

        def _merge_tv_stats(all_stats):
            merged = {'total_series': 0, 'total_episodes': 0, 'added': 0, 'updated': 0,
                      'skipped': 0, 'errors': 0, 'duration': 0.0, 'skipped_items': [], 'added_items': []}
            for inst_name, s in all_stats:
                for k in ('total_series', 'total_episodes', 'added', 'updated', 'skipped', 'errors'):
                    merged[k] += s.get(k, 0)
                merged['duration'] += s.get('duration', 0.0)
                merged['skipped_items'].extend(s.get('skipped_items', []))
                merged['added_items'].extend(s.get('added_items', []))
            return merged

        print(f"INFO: [Worker Process] Starting database population: {media_type} (instance: {instance})")
        radarr_instances = config.radarr_instances
        sonarr_instances = config.sonarr_instances

        # A specific instance narrows the run to just that one, regardless of
        # which media_type was picked — the instance's own type (it can only
        # be a Radarr or a Sonarr instance) decides what actually runs. "all"
        # (the default) keeps the original behavior: every configured
        # instance of whichever media_type was selected.
        if instance and instance != "all":
            matched_radarr = [i for i in radarr_instances if i.name == instance]
            matched_sonarr = [i for i in sonarr_instances if i.name == instance]
            if not matched_radarr and not matched_sonarr:
                known = [i.name for i in radarr_instances] + [i.name for i in sonarr_instances]
                raise ValueError(f"Instance '{instance}' not found. Configured instances: {known}")
            radarr_instances = matched_radarr
            sonarr_instances = matched_sonarr
            # The instance's own type is authoritative — a Radarr instance can
            # only ever mean movies, a Sonarr instance only TV. Override
            # whatever media_type the caller sent so a stale/mismatched value
            # (e.g. the UI's Media Type dropdown left on the wrong setting)
            # can't silently produce a no-op run: without this, an instance
            # narrowed to (say) only Sonarr combined with media_type="movies"
            # would iterate an empty radarr_instances list, skip the tv block
            # entirely, and finish "successfully" having populated nothing.
            effective_media_type = "movies" if matched_radarr else "tv"
            if effective_media_type != media_type:
                print(f"INFO: [Worker Process] media_type '{media_type}' overridden to '{effective_media_type}' — instance '{instance}' determines its own type")
            media_type = effective_media_type
            status["media_type"] = media_type
            print(f"INFO: [Worker Process] Narrowed to instance '{instance}'")

        print(f"INFO: [Worker Process] Radarr instances: {[i.name for i in radarr_instances]}")
        print(f"INFO: [Worker Process] Sonarr instances: {[i.name for i in sonarr_instances]}")

        # Run population based on media type
        if media_type in ["movies", "both"]:
            all_movie_stats = []
            for inst in radarr_instances:
                status["movies"]["status"] = f"running ({inst.name})"
                update_status(status)
                print(f"INFO: [Worker Process] Populating movies for instance '{inst.name}'")

                try:
                    pop = DatabasePopulator.from_radarr_instance(inst, db)
                    inst_stats = pop.populate_movies(instance=inst.name)
                except Exception as e:
                    print(f"ERROR: [Worker Process] Movies failed for instance '{inst.name}': {e}")
                    inst_stats = {'total': 0, 'added': 0, 'updated': 0, 'skipped': 0, 'errors': 1,
                                  'duration': 0.0,
                                  'skipped_items': [f"Instance '{inst.name}' failed: {e}"]}
                all_movie_stats.append((inst.name, inst_stats))
                print(f"INFO: [Worker Process] Movies done for '{inst.name}': {inst_stats}")

            movie_stats = _merge_movie_stats(all_movie_stats)
            status["movies"]["status"] = "completed"
            status["movies"]["stats"] = movie_stats
            update_status(status)
            print(f"INFO: [Worker Process] All movie population complete: {movie_stats}")

        if media_type in ["tv", "both"]:
            all_tv_stats = []
            for inst in sonarr_instances:
                status["tv"]["status"] = f"running ({inst.name})"
                update_status(status)
                print(f"INFO: [Worker Process] Populating TV for instance '{inst.name}'")

                try:
                    pop = DatabasePopulator.from_sonarr_instance(inst, db)
                    inst_stats = pop.populate_tv_episodes(instance=inst.name)
                except Exception as e:
                    print(f"ERROR: [Worker Process] TV failed for instance '{inst.name}': {e}")
                    inst_stats = {'total_series': 0, 'total_episodes': 0, 'added': 0, 'updated': 0,
                                  'skipped': 0, 'errors': 1, 'duration': 0.0,
                                  'skipped_items': [f"Instance '{inst.name}' failed: {e}"]}
                all_tv_stats.append((inst.name, inst_stats))
                print(f"INFO: [Worker Process] TV done for '{inst.name}': {inst_stats}")

            tv_stats = _merge_tv_stats(all_tv_stats)
            status["tv"]["status"] = "completed"
            status["tv"]["stats"] = tv_stats
            update_status(status)
            print(f"INFO: [Worker Process] All TV population complete: {tv_stats}")

        # Mark as completed
        status["completed"] = True
        status["running"] = False
        update_status(status)
        print("INFO: [Worker Process] Database population completed successfully")

    except Exception as e:
        print(f"ERROR: [Worker Process] Database population failed: {e}")
        import traceback
        traceback.print_exc()

        status["error"] = str(e)
        status["running"] = False
        status["completed"] = True
        update_status(status)


async def populate_database(background_tasks: BackgroundTasks, media_type: str = "both", dependencies: dict = None, instance: str = "all"):
    """
    Populate Chronarr database from Radarr/Sonarr sources in a separate process.
    This keeps this container's API responsive during population.

    Args:
        background_tasks: FastAPI background tasks (not used - kept for compatibility)
        media_type: Type of media to populate ("movies", "tv", or "both")
        dependencies: Dictionary with dependencies (not used in multiprocessing mode)
        instance: Specific instance name to populate (e.g. "sonarr_4k"), or "all"
            (default) for every configured instance of the given media_type

    Returns:
        Status message indicating population has started
    """
    global _populate_process

    if media_type not in ["both", "movies", "tv"]:
        raise HTTPException(status_code=400, detail="media_type must be 'both', 'movies', or 'tv'")

    # Check if process is already running
    if _populate_process and _populate_process.is_alive():
        return {
            "status": "already_running",
            "message": "Database population is already in progress"
        }

    # Initialize status file
    initial_status = {
        "running": True,
        "media_type": media_type,
        "instance": instance,
        "start_time": datetime.now().isoformat(),
        "movies": {"status": "pending", "stats": None},
        "tv": {"status": "pending", "stats": None},
        "completed": False,
        "error": None
    }

    try:
        with open(POPULATE_STATUS_FILE, 'w') as f:
            json.dump(initial_status, f)
    except Exception as e:
        print(f"ERROR: Failed to initialize status file: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to initialize status tracking: {e}")

    # Start population in separate process
    _populate_process = multiprocessing.Process(
        target=_populate_worker_process,
        args=(media_type, POPULATE_STATUS_FILE, instance),
        daemon=False  # Keep process alive even if parent exits
    )
    _populate_process.start()

    _log("INFO", f"Database population process started for: {media_type} (instance: {instance})")
    return {
        "status": "started",
        "media_type": media_type,
        "instance": instance,
        "message": f"Database population started for {media_type}" + (f" ({instance})" if instance != "all" else "")
    }


async def get_populate_status():
    """Get the current status of database population from status file"""
    global _populate_process

    # Check if status file exists
    if not os.path.exists(POPULATE_STATUS_FILE):
        return {"running": False, "completed": False}

    # Read status from file
    try:
        with open(POPULATE_STATUS_FILE, 'r') as f:
            status = json.load(f)

        # Check if process is still alive
        if _populate_process:
            status["process_alive"] = _populate_process.is_alive()
            if not _populate_process.is_alive() and status.get("running"):
                # Process died unexpectedly
                status["running"] = False
                status["completed"] = True
                if not status.get("error"):
                    status["error"] = "Process terminated unexpectedly"

        return status

    except Exception as e:
        print(f"ERROR: Failed to read status file: {e}")
        return {
            "running": False,
            "completed": True,
            "error": f"Failed to read status: {e}"
        }

# Instance names the wizard has written to .env this process, but that aren't
# live yet because chronarr-core hasn't been restarted to pick them up. The
# InstanceRegistry alone can't catch "save the same new instance twice" —
# from its point of view neither save happened. This resets naturally on the
# next real restart, which is exactly when it should, since by then the
# registry knows about them for real.
_pending_wizard_instances: set = set()


def _wizard_test_api(url: str, api_key: str) -> dict:
    """Hit Radarr/Sonarr's system status endpoint to check the URL+key work.

    Both apps expose the same path, so one function covers either. Returns
    {"success": True} or {"success": False, "error": "..."} — never raises,
    the wizard endpoints turn a failure into an HTTP error themselves.
    """
    try:
        base = url.rstrip("/")
        resp = requests.get(f"{base}/api/v3/system/status", headers={"X-Api-Key": api_key}, timeout=10)
        resp.raise_for_status()
        return {"success": True}
    except Exception as e:
        return {"success": False, "error": str(e)}


def _wizard_fetch_root_folders(url: str, api_key: str) -> list:
    """Ask Radarr/Sonarr for its configured root folders.

    Both apps expose the same path. Only called once the API test above has
    already passed, so a failure here is worth logging but not worth
    failing the whole test over — the user typed a working URL+key, root
    folders are a convenience on top of that, not a requirement.
    """
    try:
        base = url.rstrip("/")
        resp = requests.get(f"{base}/api/v3/rootfolder", headers={"X-Api-Key": api_key}, timeout=10)
        resp.raise_for_status()
        return [rf["path"] for rf in resp.json() if rf.get("path")]
    except Exception as e:
        _log("WARNING", f"Setup wizard: could not fetch root folders from {url}: {e}")
        return []


def _wizard_test_db(media_type, db_type, db_host, db_port, db_name, db_user, db_password, db_path, label="") -> dict:
    """Try building a direct DB client — its constructor tests the connection itself.

    Same {"success": ...} shape as _wizard_test_api(). The client is thrown
    away either way; this only exists to find out if it *would* connect.
    `label` (e.g. "sonarr_strm (testing)") is just for the log lines this
    produces — the instance doesn't exist yet, so there's nothing to look up.
    """
    try:
        if media_type == "radarr":
            from clients.radarr_db_client import RadarrDbClient as DbClient
        else:
            from clients.sonarr_db_client import SonarrDbClient as DbClient

        if db_type == "sqlite":
            DbClient(db_type="sqlite", db_path=db_path, instance_name=label)
        else:
            DbClient(
                db_type=db_type,
                db_host=db_host,
                db_port=db_port or 5432,
                db_name=db_name,
                db_user=db_user,
                db_password=db_password,
                instance_name=label,
            )
        return {"success": True}
    except Exception as e:
        return {"success": False, "error": str(e)}


def register_routes(app, dependencies: dict):
    """Register all routes. Webhook routes are registered per-instance dynamically."""

    # Backward-compat aliases for single-instance users: /webhook/sonarr, /webhook/radarr
    @app.post("/webhook/sonarr")
    async def _sonarr_webhook_default(request: Request, background_tasks: BackgroundTasks):
        return await sonarr_webhook(request, background_tasks, dependencies, instance="sonarr")

    @app.post("/webhook/radarr")
    async def _radarr_webhook_default(request: Request, background_tasks: BackgroundTasks):
        return await radarr_webhook(request, background_tasks, dependencies, instance="radarr")

    # Per-instance webhook routes derived from discovered instance names.
    # Each instance named "radarr_4k" gets /radarr_4k/webhook; the default "radarr"
    # instance gets /radarr/webhook in addition to the /webhook/radarr alias above.
    registry = dependencies.get("registry")
    if registry:
        for name in registry.radarr_names:
            _inst = name  # capture for closure

            async def _radarr_instance_handler(request: Request, background_tasks: BackgroundTasks, _n=_inst):
                return await radarr_webhook(request, background_tasks, dependencies, instance=_n)

            app.add_api_route(
                f"/{name}/webhook",
                _radarr_instance_handler,
                methods=["POST"],
                name=f"radarr_webhook_{name}",
            )

        for name in registry.sonarr_names:
            _inst = name

            async def _sonarr_instance_handler(request: Request, background_tasks: BackgroundTasks, _n=_inst):
                return await sonarr_webhook(request, background_tasks, dependencies, instance=_n)

            app.add_api_route(
                f"/{name}/webhook",
                _sonarr_instance_handler,
                methods=["POST"],
                name=f"sonarr_webhook_{name}",
            )

    @app.post("/webhook/maintainarr")
    async def _maintainarr_webhook(request: Request, background_tasks: BackgroundTasks):
        return await maintainarr_webhook(request, background_tasks, dependencies)

    @app.get("/api/instances")
    async def _api_instances():
        """Return all configured instances with their webhook paths and connection status."""
        registry = dependencies.get("registry")
        cfg = dependencies.get("config")
        if not registry or not cfg:
            raise HTTPException(status_code=503, detail="Registry not initialised")

        radarr_list = [
            {
                "name": inst.name,
                "webhook_path": f"/{inst.name}/webhook",
                "connected": registry.radarr_status(inst.name).get("connected", False),
                "method": registry.radarr_status(inst.name).get("method"),
            }
            for inst in cfg.radarr_instances
        ]
        sonarr_list = [
            {
                "name": inst.name,
                "webhook_path": f"/{inst.name}/webhook",
                "connected": registry.sonarr_status(inst.name).get("connected", False),
                "method": registry.sonarr_status(inst.name).get("method"),
            }
            for inst in cfg.sonarr_instances
        ]
        return {"radarr": radarr_list, "sonarr": sonarr_list}

    @app.get("/api/settings/integration-key")
    async def _get_integration_key_status(reveal: bool = False):
        return await get_integration_key_status(dependencies, reveal)

    @app.post("/api/settings/integration-key")
    async def _set_integration_key(payload: IntegrationKeyRequest):
        return await set_integration_key(payload, dependencies)

    @app.post("/api/instance-migration")
    async def _instance_migration(payload: InstanceMigrationRequest, request: Request):
        _require_integration_key(request)
        return await instance_migration(payload, dependencies)

    @app.post("/api/dates/query")
    async def _query_dates(payload: DateQueryRequest, request: Request):
        _require_integration_key(request)
        return await query_dates(payload, dependencies)

    @app.post("/api/dates/carry")
    async def _carry_dates(payload: DateCarryRequest, request: Request):
        _require_integration_key(request)
        return await carry_dates(payload, dependencies)

    @app.get("/api/duplicates")
    async def _list_duplicate_instances(media_type: str = "movie"):
        # Unauthenticated like the rest of the settings/wizard surface — this
        # is a UI report for the person already in Chronarr's own Settings
        # page, not something Doorman calls, so it doesn't need the Doorman
        # integration key.
        return await list_duplicate_instances(dependencies, media_type)

    @app.post("/api/duplicates/resolve")
    async def _resolve_duplicate_instance(payload: DuplicateResolveRequest):
        return await resolve_duplicate_instance(payload, dependencies)

    @app.get("/api/wizard/instance-details")
    async def _wizard_instance_details(media_type: str, name: str = ""):
        """Look up one instance's full config, for pre-filling the wizard's Edit form.

        Returns the same fields the wizard form collects (url, api_key,
        root_folders, paths, DB block) straight from the live config object
        — no need to re-read or re-parse the env files, config already has
        it resolved. Includes the API key and DB password: this endpoint
        exists specifically so Edit doesn't make someone retype secrets
        they've already set, and they're already visible to anyone who can
        reach /api/wizard/env-backup anyway.
        """
        cfg = dependencies.get("config")
        if not cfg:
            raise HTTPException(status_code=503, detail="Config not initialised")

        if media_type not in ("radarr", "sonarr"):
            raise HTTPException(status_code=400, detail="media_type must be 'radarr' or 'sonarr'")

        instance_name = f"{media_type}_{name.lower()}" if name else media_type
        instances = cfg.radarr_instances if media_type == "radarr" else cfg.sonarr_instances
        match = next((i for i in instances if i.name == instance_name), None)
        if not match:
            raise HTTPException(status_code=404, detail=f"No instance named '{instance_name}' found")

        return {
            "media_type": media_type,
            "name": name,
            "url": match.url,
            "api_key": match.api_key,
            "root_folders": match.root_folders,
            "movie_paths": getattr(match, "movie_paths", None),
            "tv_paths": getattr(match, "tv_paths", None),
            "db_type": match.db_type or None,
            "db_host": match.db_host or None,
            "db_port": match.db_port or None,
            "db_name": match.db_name or None,
            "db_user": match.db_user or None,
            "db_password": match.db_password or None,
            "db_path": match.db_path or None,
        }

    @app.post("/api/wizard/test-connection")
    async def _wizard_test_connection(payload: WizardConnectionTestRequest):
        """Setup wizard: try connecting with whatever the user has typed so far.

        Doesn't write anything or touch the registry — just reports whether
        the API URL+key and/or the DB block actually work, so the wizard
        can show a real pass/fail before the user hits Save.
        """
        label = f"{payload.media_type}_{payload.name.lower()} (testing)" if payload.name else f"{payload.media_type} (testing)"
        result = {}
        if payload.url and payload.api_key:
            result["api"] = _wizard_test_api(payload.url, payload.api_key)
            if result["api"]["success"]:
                result["api"]["root_folders"] = _wizard_fetch_root_folders(payload.url, payload.api_key)
        if payload.db_type:
            result["db"] = _wizard_test_db(
                payload.media_type, payload.db_type, payload.db_host, payload.db_port,
                payload.db_name, payload.db_user, payload.db_password, payload.db_path,
                label=label,
            )
        return result

    @app.post("/api/wizard/save-instance")
    async def _wizard_save_instance(payload: WizardSaveInstanceRequest):
        """Setup wizard: validate, then write one instance to .env / .env.secrets.

        Either every check below passes and both files get written, or
        nothing gets written at all — no half-applied instance sitting in
        the config. Restarting chronarr-core is still required to actually
        pick the new instance up; that limitation is explained in the docs
        rather than hidden from the caller.
        """
        from config.env_writer import (
            build_env_updates, upsert_env_file, validate_name_segment, InstanceNameError, backup_env_files,
        )

        registry = dependencies.get("registry")
        if not registry:
            raise HTTPException(status_code=503, detail="Registry not initialised")

        if payload.media_type not in ("radarr", "sonarr"):
            raise HTTPException(status_code=400, detail="media_type must be 'radarr' or 'sonarr'")

        # Check against what's actually running, not just what's in the file —
        # someone may have hand-edited .env since the last restart.
        existing_names = set(registry.radarr_names) | set(registry.sonarr_names)

        if payload.name:
            try:
                name_segment = validate_name_segment(
                    payload.name, existing_names, payload.media_type, require_exists=payload.edit_existing
                )
            except InstanceNameError as e:
                raise HTTPException(status_code=400, detail=str(e))
        else:
            # Empty name means "the default instance" — still needs the same
            # existence check as a named one, just inline since there's no
            # segment to run through validate_name_segment for.
            name_segment = ""
            default_exists = payload.media_type in existing_names
            if payload.edit_existing and not default_exists:
                raise HTTPException(
                    status_code=400,
                    detail=f"No default {payload.media_type} instance exists to edit.",
                )
            if not payload.edit_existing and default_exists:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"The default {payload.media_type} instance is already configured. "
                        "Give this one a name to add it as an additional instance instead."
                    ),
                )

        instance_name = f"{payload.media_type}_{name_segment.lower()}" if name_segment else payload.media_type
        # The pending-instance guard only matters for adds — it exists to
        # stop the same brand-new name being saved twice before a restart.
        # Editing an already-live instance repeatedly before restarting is
        # the normal workflow (fix a typo, test again), not a collision.
        if not payload.edit_existing and instance_name in _pending_wizard_instances:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"'{instance_name}' was already saved by the wizard this session but hasn't "
                    "gone live yet — restart chronarr-core to pick it up before adding it again."
                ),
            )

        if payload.db_type == "sqlite" and payload.db_path and not Path(payload.db_path).exists():
            raise HTTPException(
                status_code=400,
                detail=f"SQLite path '{payload.db_path}' doesn't exist in this container — check the volume mount",
            )

        if not payload.force:
            api_result = _wizard_test_api(payload.url, payload.api_key)
            if not api_result["success"]:
                raise HTTPException(
                    status_code=400,
                    detail=f"Connection test failed: {api_result['error']}. Save again with force=true to skip this check.",
                )
            if payload.db_type:
                db_result = _wizard_test_db(
                    payload.media_type, payload.db_type, payload.db_host, payload.db_port,
                    payload.db_name, payload.db_user, payload.db_password, payload.db_path,
                    label=f"{instance_name} (pre-save test)",
                )
                if not db_result["success"]:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Database connection test failed: {db_result['error']}. Save again with force=true to skip this check.",
                    )

        fields = payload.dict(exclude={"media_type", "name", "force", "edit_existing"})
        env_updates, secret_updates = build_env_updates(payload.media_type, name_segment, fields)

        # Cheap insurance — every wizard write gets a snapshot of what the
        # files looked like just before, so a bad save is never a dead end.
        # Same format /api/wizard/env-backup produces, restorable the same way.
        backup_env_files(Path(".env"), Path(".env.secrets"), Path("backups"))

        env_changed = upsert_env_file(Path(".env"), env_updates, instance_label=instance_name)
        secrets_changed = upsert_env_file(Path(".env.secrets"), secret_updates, instance_label=instance_name)
        _pending_wizard_instances.add(instance_name)

        _log("INFO", f"Setup wizard: wrote instance '{instance_name}' to .env/.env.secrets — restart required to apply")

        return {
            "instance_name": instance_name,
            "webhook_path": f"/{instance_name}/webhook",
            "env_changed": env_changed,
            "secrets_changed": secrets_changed,
            "restart_required": True,
            "restart_reason": (
                "chronarr-core builds its instance registry once at startup — "
                "restart it to pick up this instance."
            ),
        }

    @app.post("/api/wizard/delete-instance")
    async def _wizard_delete_instance(payload: WizardDeleteInstanceRequest):
        """Setup wizard: remove one instance's env vars from .env / .env.secrets.

        Same "must exist" name validation as editing, same automatic
        pre-write snapshot as every other wizard write. Removing the vars
        doesn't remove the instance from Docker's own baked-in environment
        (if it was there before, e.g. present when the container was
        created) — restart_reason says so explicitly rather than implying
        a restart alone is always enough.
        """
        from config.env_writer import (
            remove_instance_keys, validate_name_segment, InstanceNameError, backup_env_files,
        )

        registry = dependencies.get("registry")
        if not registry:
            raise HTTPException(status_code=503, detail="Registry not initialised")

        if payload.media_type not in ("radarr", "sonarr"):
            raise HTTPException(status_code=400, detail="media_type must be 'radarr' or 'sonarr'")

        existing_names = set(registry.radarr_names) | set(registry.sonarr_names)

        if payload.name:
            try:
                name_segment = validate_name_segment(payload.name, existing_names, payload.media_type, require_exists=True)
            except InstanceNameError as e:
                raise HTTPException(status_code=400, detail=str(e))
        else:
            name_segment = ""
            if payload.media_type not in existing_names:
                raise HTTPException(
                    status_code=400,
                    detail=f"No default {payload.media_type} instance exists to delete.",
                )

        instance_name = f"{payload.media_type}_{name_segment.lower()}" if name_segment else payload.media_type
        prefix = f"{payload.media_type.upper()}_{name_segment}_" if name_segment else f"{payload.media_type.upper()}_"

        backup_env_files(Path(".env"), Path(".env.secrets"), Path("backups"))

        env_changed = remove_instance_keys(Path(".env"), prefix, instance_label=instance_name)
        secrets_changed = remove_instance_keys(Path(".env.secrets"), prefix, instance_label=instance_name)
        _pending_wizard_instances.discard(instance_name)

        _log("INFO", f"Setup wizard: removed instance '{instance_name}' from .env/.env.secrets — restart required to apply")

        return {
            "instance_name": instance_name,
            "env_changed": env_changed,
            "secrets_changed": secrets_changed,
            "restart_required": True,
            "restart_reason": (
                "chronarr-core builds its instance registry once at startup. A plain restart "
                "isn't always enough — if this instance's env vars were present when the "
                "container was first created, Docker's own env_file injection baked them into "
                "the container and a restart alone won't drop them. Recreate the container "
                "(docker compose up -d --force-recreate, or down + up) to be sure they're gone."
            ),
        }

    @app.get("/api/wizard/env-backup")
    async def _wizard_env_backup():
        """Download the current .env + .env.secrets as one backup file.

        A literal snapshot of both files' raw text, comments and all —
        restoring it writes them back byte-for-byte. This file contains real
        API keys and database passwords in plain text, same as .env.secrets
        itself does; store it somewhere as secure as that file.
        """
        from config.env_writer import read_env_files
        from version_utils import get_version

        content = read_env_files(Path(".env"), Path(".env.secrets"))
        payload = {
            "chronarr_version": get_version(),
            "exported_at": datetime.now(timezone.utc).isoformat(),
            **content,
        }
        filename = f"chronarr-env-backup-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}.json"
        return Response(
            content=json.dumps(payload, indent=2),
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.post("/api/wizard/env-restore")
    async def _wizard_env_restore(payload: WizardEnvRestoreRequest):
        """Restore .env + .env.secrets from a backup produced by /api/wizard/env-backup.

        The current files are snapshotted first, the same as every wizard
        save already does — restoring the wrong file, or one from an
        incompatible version, isn't a dead end either.
        """
        from config.env_writer import write_env_files, backup_env_files

        pre_restore_backup = backup_env_files(Path(".env"), Path(".env.secrets"), Path("backups"))
        write_env_files(Path(".env"), Path(".env.secrets"), payload.env, payload.env_secrets)

        _log("INFO", f"Setup wizard: restored .env/.env.secrets from an uploaded backup (pre-restore snapshot: {pre_restore_backup})")

    # ---------------------------
    # Log file endpoints
    # ---------------------------
    # Only chronarr.log (current) and its rotated backups (chronarr.log.1/.2/.3)
    # ever exist in LOG_DIR — validate every filename against this before
    # touching the filesystem so a request can't read/download anything else.
    _LOG_FILENAME_RE = re.compile(r"^chronarr\.log(\.\d+)?$")

    def _log_dir() -> Path:
        return Path(os.environ.get("LOG_DIR", "/app/data/logs"))

    def _validated_log_path(filename: str) -> Path:
        if not _LOG_FILENAME_RE.match(filename):
            raise HTTPException(status_code=404, detail="Log file not found")
        path = _log_dir() / filename
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Log file not found")
        return path

    @app.get("/api/logs")
    async def _list_logs():
        """List the current log file and any rotated backups, newest first."""
        log_dir = _log_dir()
        files = []
        if log_dir.is_dir():
            for path in log_dir.iterdir():
                if _LOG_FILENAME_RE.match(path.name):
                    stat = path.stat()
                    files.append({
                        "filename": path.name,
                        "size_bytes": stat.st_size,
                        "modified_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
                        "is_current": path.name == "chronarr.log",
                    })
        # Current log first, then rotated backups oldest-suffix-last (.1 before .2, etc.)
        files.sort(key=lambda f: (not f["is_current"], f["filename"]))
        return {"files": files}

    @app.get("/api/logs/{filename}/tail")
    async def _tail_log(filename: str, lines: int = 200):
        """Return the last N lines of a log file as JSON, for the in-browser viewer.

        Reads the whole file to get an accurate tail (these files cap at 50MB
        per the rotation policy — fast enough for occasional viewing) rather
        than an approximate byte-offset seek.
        """
        lines = max(1, min(lines, 5000))  # keep the response itself reasonable
        path = _validated_log_path(filename)
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                tail = list(deque(f, maxlen=lines))
        except OSError as e:
            raise HTTPException(status_code=500, detail=f"Failed to read log file: {e}")
        return {
            "filename": filename,
            "lines": [line.rstrip("\n") for line in tail],
            "returned_count": len(tail),
        }

    @app.get("/api/logs/{filename}/download")
    async def _download_log(filename: str):
        """Download a log file as-is."""
        from fastapi.responses import FileResponse
        path = _validated_log_path(filename)
        return FileResponse(path, media_type="text/plain", filename=filename)

    # ---------------------------
    # Unresolved plugin lookups
    # ---------------------------
    # /api/lookup/movie and /api/lookup/episode record a row here every time
    # they answer "not found" — see lookup_movie()/lookup_episode() above.
    # These two endpoints let the web UI show and clear that list instead of
    # it only existing as a line in chronarr.log.

    @app.get("/api/unresolved-lookups")
    async def _list_unresolved_lookups(include_dismissed: bool = False):
        db = dependencies.get("db")
        if not db:
            raise HTTPException(status_code=500, detail="Database not available")
        rows = db.get_unresolved_lookups(include_dismissed=include_dismissed)
        return {"lookups": [dict(row) for row in rows]}

    @app.post("/api/unresolved-lookups/{lookup_id}/dismiss")
    async def _dismiss_unresolved_lookup(lookup_id: int):
        db = dependencies.get("db")
        if not db:
            raise HTTPException(status_code=500, detail="Database not available")
        dismissed = db.dismiss_unresolved_lookup(lookup_id)
        if not dismissed:
            raise HTTPException(status_code=404, detail="Unresolved lookup not found")
        return {"dismissed": True, "id": lookup_id}

    @app.post("/api/unresolved-lookups/dismiss-all")
    async def _dismiss_all_unresolved_lookups():
        db = dependencies.get("db")
        if not db:
            raise HTTPException(status_code=500, detail="Database not available")
        count = db.dismiss_all_unresolved_lookups()
        return {"dismissed_count": count}

        return {
            "restored": True,
            "pre_restore_backup": str(pre_restore_backup) if pre_restore_backup else None,
            "restart_required": True,
            "restart_reason": (
                "Restored files only take effect after chronarr-core restarts and reloads its environment."
            ),
        }

    @app.get("/health")
    async def _health() -> HealthResponse:
        return await health(dependencies)

    @app.get("/health/simple")
    async def _health_simple():
        """Simple health check for Docker without external dependencies"""
        return {"status": "healthy", "service": "chronarr-core"}

    @app.get("/stats")
    async def _get_stats():
        return await get_stats(dependencies)

    @app.get("/batch/status") 
    async def _batch_status():
        return await batch_status(dependencies)

    @app.get("/debug/movie/{imdb_id}")
    async def _debug_movie_import_date(imdb_id: str):
        return await debug_movie_import_date(imdb_id, dependencies)

    @app.get("/debug/movie/{imdb_id}/history")
    async def _debug_movie_history(imdb_id: str):
        return await debug_movie_history(imdb_id, dependencies)

    @app.delete("/database/episode/{imdb_id}/{season}/{episode}")
    async def _delete_episode(imdb_id: str, season: int, episode: int):
        return await delete_episode(imdb_id, season, episode, dependencies)
    
    @app.post("/api/episodes/{imdb_id}/{season}/{episode}/update-nfo")
    async def _update_episode_nfo(imdb_id: str, season: int, episode: int, request: Request):
        return await update_episode_nfo(imdb_id, season, episode, request, dependencies)

    @app.delete("/database/series/{imdb_id}/episodes")
    async def _delete_series_episodes(imdb_id: str):
        return await delete_series_episodes(imdb_id, dependencies)

    @app.delete("/database/movie/{imdb_id}")
    async def _delete_movie(imdb_id: str):
        return await delete_movie(imdb_id, dependencies)

    @app.post("/database/cleanup/orphaned-episodes")
    async def _cleanup_orphaned_episodes():
        return await cleanup_orphaned_episodes(dependencies)

    @app.post("/database/cleanup/orphaned-movies")
    async def _cleanup_orphaned_movies():
        return await cleanup_orphaned_movies(dependencies)

    @app.post("/database/cleanup/orphaned-series")
    async def _cleanup_orphaned_series():
        return await cleanup_orphaned_series(dependencies)

    @app.post("/manual/cleanup-orphaned")
    async def _cleanup_orphaned_records_hybrid(request: OrphanedCleanupRequest):
        return await cleanup_orphaned_records_hybrid(request, dependencies)

    # Scheduled Cleanup Endpoints
    @app.post("/admin/scheduled-cleanups")
    async def _create_scheduled_cleanup(request: CreateScheduledCleanupRequest):
        return await create_scheduled_cleanup(request, dependencies)

    @app.get("/admin/scheduled-cleanups")
    async def _get_scheduled_cleanups(enabled_only: bool = False):
        return await get_scheduled_cleanups(dependencies, enabled_only)

    @app.get("/admin/scheduled-cleanups/{cleanup_id}")
    async def _get_scheduled_cleanup(cleanup_id: int):
        return await get_scheduled_cleanup(cleanup_id, dependencies)

    @app.put("/admin/scheduled-cleanups/{cleanup_id}")
    async def _update_scheduled_cleanup(cleanup_id: int, request: UpdateScheduledCleanupRequest):
        return await update_scheduled_cleanup(cleanup_id, request, dependencies)

    @app.delete("/admin/scheduled-cleanups/{cleanup_id}")
    async def _delete_scheduled_cleanup(cleanup_id: int):
        return await delete_scheduled_cleanup(cleanup_id, dependencies)

    @app.post("/admin/scheduled-cleanups/{cleanup_id}/trigger")
    async def _trigger_scheduled_cleanup(cleanup_id: int):
        return await trigger_scheduled_cleanup(cleanup_id, dependencies)

    @app.get("/admin/cleanup-executions")
    async def _get_cleanup_executions(schedule_id: int = None, limit: int = 50):
        return await get_cleanup_executions(dependencies, schedule_id, limit)

    @app.post("/database/backfill/movie-release-dates")
    async def _backfill_movie_release_dates():
        return await backfill_movie_release_dates(dependencies)

    @app.post("/database/verify/nfo-sync")
    async def _verify_nfo_sync(media_type: str = "both"):
        return await verify_nfo_sync(dependencies, media_type)

    @app.post("/database/fix/nfo-sync")
    async def _fix_nfo_sync_issues(media_type: str = "both"):
        return await fix_nfo_sync_issues(dependencies, media_type)

    @app.post("/manual/scan")
    async def _manual_scan(background_tasks: BackgroundTasks, path: Optional[str] = None, scan_type: str = "both", scan_mode: str = "smart"):
        return await manual_scan(background_tasks, path, scan_type, scan_mode, dependencies)

    @app.get("/api/scan/status")
    async def _scan_status():
        return await get_scan_status()

    @app.post("/admin/populate-database")
    async def _populate_database(background_tasks: BackgroundTasks, media_type: str = "both", instance: str = "all"):
        return await populate_database(background_tasks, media_type, dependencies, instance)

    @app.get("/api/populate/status")
    async def _populate_status():
        return await get_populate_status()

    @app.post("/tv/scan-season")
    async def _scan_tv_season(background_tasks: BackgroundTasks, request: TVSeasonRequest):
        return await scan_tv_season(background_tasks, request, dependencies)

    @app.post("/tv/scan-episode")
    async def _scan_tv_episode(background_tasks: BackgroundTasks, request: TVEpisodeRequest):
        return await scan_tv_episode(background_tasks, request, dependencies)

    @app.post("/test/bulk-update")
    async def _test_bulk_update():
        return await test_bulk_update(dependencies)

    @app.post("/test/movie-scan")
    async def _test_movie_scan():
        return await test_movie_scan(dependencies)

    @app.post("/bulk/update")
    async def _trigger_bulk_update(background_tasks: BackgroundTasks):
        return await trigger_bulk_update(background_tasks, dependencies)

    @app.get("/debug/movie/{imdb_id}/priority")
    async def _debug_movie_priority_logic(imdb_id: str):
        return await debug_movie_priority_logic(imdb_id, dependencies)

    @app.get("/debug/tmdb/{imdb_id}")
    async def _debug_tmdb_lookup(imdb_id: str):
        return await debug_tmdb_lookup(imdb_id, dependencies)

    # ---------------------------
    # Emby Plugin Lookup Endpoints
    # ---------------------------
    
    @app.get("/api/lookup/episode/{imdb_id}/{season}/{episode}")
    async def _lookup_episode(imdb_id: str, season: int, episode: int, instance: str = None):
        return await lookup_episode(imdb_id, season, episode, dependencies, instance)

    @app.get("/api/lookup/movie/{imdb_id}")
    async def _lookup_movie(imdb_id: str, instance: str = None):
        return await lookup_movie(imdb_id, dependencies, instance)
    
    @app.get("/api/lookup/movie/title/{title}")
    async def _lookup_movie_by_title(title: str, year: str = None):
        return await lookup_movie_by_title(title, year, dependencies)
    
    @app.post("/api/lookup/movie/path")
    async def _lookup_movie_by_path(request: Request):
        data = await request.json()
        nfo_path = data.get("nfo_path")
        if not nfo_path:
            raise HTTPException(status_code=400, detail="nfo_path required")
        return await lookup_movie_comprehensive(nfo_path, dependencies)
    
    @app.get("/api/debug/movie/{title}")
    async def _debug_movie_lookup(title: str):
        """Debug endpoint to check what movies exist for a given title"""
        db = dependencies.get("db")
        with db.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT imdb_id, title, dateadded, source FROM movies WHERE LOWER(title) LIKE LOWER(%s)", (f"%{title}%",))
            movies = cursor.fetchall()
            return {"title_search": title, "matches": [dict(row) for row in movies]}

    # Include monitoring routes
    from api.monitoring_routes import router as monitoring_router
    app.include_router(monitoring_router)
    
    # ---------------------------
    # Web Interface Moved to Separate Container  
    # ---------------------------
    # Web interface routes have been moved to the chronarr-web container
    # for performance isolation. The core container only handles:
    # - Webhooks (/webhook/*)
    # - Manual scans (/manual/*)  
    # - Database operations (/database/*)
    # - Health checks (/health)
    # 
    # Web interface available on separate container port 8081
    
    async def nfo_repair_scan():
        """Scan filesystem for episodes/movies missing dateadded elements in NFO files"""
        import os
        import xml.etree.ElementTree as ET
        
        config = dependencies.get("config")
        db = dependencies.get("db")
        
        if not config or not db:
            raise HTTPException(status_code=500, detail=f"Dependencies not available - config:{config is not None}, db:{db is not None}")
        
        print("🔧 Starting NFO repair scan from core container")
        
        import time
        scan_start_time = time.time()
        
        missing_items = {
            "episodes": [],
            "movies": []
        }
        
        # Track total files processed for statistics
        total_tv_files_checked = 0
        total_movie_files_checked = 0
        
        try:
            # Use filesystem-first approach: find all NFO files missing dateadded
            print("📺 Scanning NFO files directly for missing dateadded elements")
            
            # Get TV and Movie library paths from config  
            tv_path = getattr(config, 'tv_library_path', '/media/TV')
            movie_path = getattr(config, 'movie_library_path', '/media/Movies') 
            
            print(f"📁 Scanning TV path: {tv_path}")
            print(f"📁 Scanning Movie path: {movie_path}")
            
            import subprocess
            import re
            
            # Separate tracking for TV and movie missing files
            missing_tv_nfo_files = []
            missing_movie_nfo_files = []
            
            # Find all NFO files in TV directory
            if os.path.exists(tv_path):
                _log("DEBUG", "Finding all TV NFO files...")
                try:
                    # Use find to get all NFO files
                    find_result = subprocess.run(
                        ['find', tv_path, '-name', '*.nfo', '-type', 'f'],
                        capture_output=True, text=True, timeout=60
                    )
                    
                    if find_result.returncode == 0:
                        tv_nfo_files = find_result.stdout.strip().split('\n')
                        tv_nfo_files = [f for f in tv_nfo_files if f]  # Remove empty strings
                        print(f"📊 Found {len(tv_nfo_files)} TV NFO files")
                        
                        # Check each NFO file for missing dateadded
                        for i, nfo_file in enumerate(tv_nfo_files):
                            total_tv_files_checked = i + 1  # Track progress
                            
                            if i % 1000 == 0 and i > 0:
                                elapsed = time.time() - scan_start_time
                                print(f"📊 Progress: {i}/{len(tv_nfo_files)} TV NFO files checked in {elapsed:.1f}s, {len(missing_tv_nfo_files)} missing found")
                            
                            # Timeout check
                            if time.time() - scan_start_time > 180:  # 3 minutes
                                print(f"⏰ TV NFO scan timeout after 3 minutes - checked {i}/{len(tv_nfo_files)} files")
                                break
                            
                            try:
                                # Use grep to quickly check if dateadded exists
                                grep_result = subprocess.run(
                                    ['grep', '-l', '<dateadded>', nfo_file],
                                    capture_output=True, text=True, timeout=5
                                )
                                
                                # If grep returns non-zero, dateadded is missing
                                if grep_result.returncode != 0:
                                    missing_tv_nfo_files.append(nfo_file)
                                    
                                    # Log specific files we're looking for
                                    if 'Hudson' in nfo_file and 'S08E05' in nfo_file:
                                        _log("DEBUG", f"FOUND MISSING: Hudson & Rex S08E05 at {nfo_file}")
                                    if 'Star Trek' in nfo_file and 'S03E07' in nfo_file:
                                        _log("DEBUG", f"FOUND MISSING: Star Trek SNW S03E07 at {nfo_file}")
                                        
                            except subprocess.TimeoutExpired:
                                print(f"⏰ Timeout checking {nfo_file}")
                                continue
                            except Exception as e:
                                print(f"⚠️ Error checking {nfo_file}: {e}")
                                continue
                                
                    else:
                        print(f"❌ Error finding TV NFO files: {find_result.stderr}")
                        
                except subprocess.TimeoutExpired:
                    print("⏰ Find command timeout for TV files")
                except Exception as e:
                    print(f"❌ Error scanning TV directory: {e}")
            else:
                print(f"❌ TV path does not exist: {tv_path}")
            
            print(f"📊 Found {len(missing_tv_nfo_files)} TV NFO files missing dateadded elements")
            
            # Convert TV file paths to episode information with direct NFO parsing
            def extract_imdb_from_nfo_content(nfo_file, is_episode=True, verbose_logging=True):
                """Extract IMDb ID directly from NFO file content - we already know the file exists"""
                imdb_id = "unknown"
                
                try:
                    # Try to parse the NFO file we already know exists (since grep found it missing dateadded)
                    tree = ET.parse(nfo_file)
                    root = tree.getroot()
                    
                    # Method 1: Check <imdb> tag
                    imdb_elem = root.find("imdb")
                    if imdb_elem is not None and imdb_elem.text:
                        imdb_text = imdb_elem.text.strip()
                        if imdb_text.startswith('tt'):
                            if verbose_logging:
                                print(f"✅ Found IMDb {imdb_text} in <imdb> tag: {os.path.basename(nfo_file)}")
                            return imdb_text
                    
                    # Method 2: Check <uniqueid type="imdb"> tags
                    for uniqueid in root.findall("uniqueid"):
                        if uniqueid.get("type") == "imdb" and uniqueid.text:
                            imdb_text = uniqueid.text.strip()
                            if imdb_text.startswith('tt'):
                                if verbose_logging:
                                    print(f"✅ Found IMDb {imdb_text} in <uniqueid type='imdb'>: {os.path.basename(nfo_file)}")
                                return imdb_text
                    
                    # Method 3: Check for IMDb pattern anywhere in NFO content
                    nfo_content = ET.tostring(root, encoding='unicode')
                    content_match = re.search(r'(tt\d{7,})', nfo_content)
                    if content_match:
                        imdb_text = content_match.group(1)
                        if verbose_logging:
                            print(f"✅ Found IMDb {imdb_text} in NFO content: {os.path.basename(nfo_file)}")
                        return imdb_text
                
                except ET.ParseError as e:
                    # Handle malformed XML by trying text-based search
                    if verbose_logging:
                        print(f"⚠️ NFO XML parse error in {os.path.basename(nfo_file)}: {e}")
                    try:
                        # Fallback: Read as text and search for IMDb patterns
                        with open(nfo_file, 'r', encoding='utf-8', errors='ignore') as f:
                            nfo_text = f.read()
                            
                        # Search for IMDb patterns in raw text
                        text_match = re.search(r'(tt\d{7,})', nfo_text)
                        if text_match:
                            imdb_text = text_match.group(1)
                            if verbose_logging:
                                print(f"✅ Found IMDb {imdb_text} in NFO text content: {os.path.basename(nfo_file)}")
                            return imdb_text
                    except Exception as text_error:
                        if verbose_logging:
                            print(f"⚠️ Error reading NFO as text {nfo_file}: {text_error}")
                        
                except Exception as e:
                    if verbose_logging:
                        print(f"⚠️ Unexpected error parsing NFO {nfo_file}: {e}")
                
                # Method 4: Fallback - check folder structure 
                if is_episode:
                    series_folder = os.path.dirname(os.path.dirname(nfo_file))
                    folder_name = os.path.basename(series_folder)
                    folder_match = re.search(r'\[imdb-(tt\d+)\]', folder_name, re.IGNORECASE)
                    if folder_match:
                        if verbose_logging:
                            print(f"✅ Found IMDb {folder_match.group(1)} in folder: {folder_name}")
                        return folder_match.group(1)
                else:
                    # For movies, check movie folder
                    movie_folder = os.path.dirname(nfo_file)
                    folder_name = os.path.basename(movie_folder)
                    folder_match = re.search(r'\[imdb-(tt\d+)\]', folder_name, re.IGNORECASE)
                    if folder_match:
                        if verbose_logging:
                            print(f"✅ Found IMDb {folder_match.group(1)} in folder: {folder_name}")
                        return folder_match.group(1)
                
                if verbose_logging:
                    print(f"❌ No IMDb ID found in {os.path.basename(nfo_file)}")
                return "unknown"
            
            for nfo_file in missing_tv_nfo_files:
                try:
                    # Parse episode info from file path
                    # Example: /media/TV/tv/Hudson & Rex (2019) [imdb-tt9111220]/Season 08/Hudson & Rex (2019)-S08E05-Episode.nfo
                    path_parts = nfo_file.split('/')
                    
                    # Look for season/episode pattern
                    season_match = re.search(r'Season\s+(\d+)', nfo_file, re.IGNORECASE)
                    episode_match = re.search(r'S(\d+)E(\d+)', os.path.basename(nfo_file), re.IGNORECASE)
                    
                    if season_match and episode_match:
                        season = int(episode_match.group(1))
                        episode = int(episode_match.group(2))
                        
                        # Extract series name and path
                        series_path = os.path.dirname(os.path.dirname(nfo_file))
                        series_name = os.path.basename(series_path)
                        
                        # Extract IMDb ID from NFO content
                        imdb_id = extract_imdb_from_nfo_content(nfo_file, is_episode=True)
                        
                        # Clean series name (remove year and imdb parts)
                        clean_series_name = re.sub(r'\s*\(\d{4}\)\s*\[imdb-[^]]+\]', '', series_name).strip()
                        
                        missing_items["episodes"].append({
                            "imdb_id": imdb_id,
                            "season": season,
                            "episode": episode,
                            "series_name": clean_series_name,
                            "series_path": series_path,
                            "dateadded": None,
                            "nfo_path": nfo_file,
                            "reason": "NFO missing dateadded element (filesystem scan)"
                        })
                        
                except Exception as e:
                    print(f"⚠️ Error parsing NFO file path {nfo_file}: {e}")
                    continue
        
            # Scan movies using filesystem grep approach
            print("🎬 Scanning movie NFO files for missing dateadded elements")
            
            # Find all NFO files in Movie directory
            if os.path.exists(movie_path):
                _log("DEBUG", f"Finding all Movie NFO files in {movie_path}...")
                try:
                    # Use find to get all NFO files
                    find_result = subprocess.run(
                        ['find', movie_path, '-name', '*.nfo', '-type', 'f'],
                        capture_output=True, text=True, timeout=60
                    )
                    
                    if find_result.returncode == 0:
                        movie_nfo_files = find_result.stdout.strip().split('\n')
                        movie_nfo_files = [f for f in movie_nfo_files if f]  # Remove empty strings
                        print(f"📊 Found {len(movie_nfo_files)} Movie NFO files")
                        
                        # Check each NFO file for missing dateadded
                        for i, nfo_file in enumerate(movie_nfo_files):
                            total_movie_files_checked = i + 1  # Track progress
                            
                            if i % 500 == 0 and i > 0:
                                elapsed = time.time() - scan_start_time
                                print(f"📊 Progress: {i}/{len(movie_nfo_files)} Movie NFO files checked in {elapsed:.1f}s, {len(missing_movie_nfo_files)} missing found")
                            
                            # Timeout check
                            if time.time() - scan_start_time > 300:  # 5 minutes total
                                print(f"⏰ Movie NFO scan timeout after 5 minutes - checked {i}/{len(movie_nfo_files)} files")
                                break
                            
                            try:
                                # Use grep to quickly check if dateadded exists
                                grep_result = subprocess.run(
                                    ['grep', '-l', '<dateadded>', nfo_file],
                                    capture_output=True, text=True, timeout=5
                                )
                                
                                # If grep returns non-zero, dateadded is missing
                                if grep_result.returncode != 0:
                                    missing_movie_nfo_files.append(nfo_file)
                                        
                            except subprocess.TimeoutExpired:
                                print(f"⏰ Timeout checking {nfo_file}")
                                continue
                            except Exception as e:
                                print(f"⚠️ Error checking {nfo_file}: {e}")
                                continue
                                
                    else:
                        print(f"❌ Error finding Movie NFO files: {find_result.stderr}")
                        
                except subprocess.TimeoutExpired:
                    print("⏰ Find command timeout for Movie files")
                except Exception as e:
                    print(f"❌ Error scanning Movie directory: {e}")
            else:
                print(f"❌ Movie path does not exist: {movie_path}")
            
            # Process missing movie NFO files
            print(f"📊 Found {len(missing_movie_nfo_files)} Movie NFO files missing dateadded elements")
            
            print(f"🎬 Processing {len(missing_movie_nfo_files)} movie NFO files for detailed information...")
            for i, nfo_file in enumerate(missing_movie_nfo_files):
                print(f"  📁 Movie {i+1}/{len(missing_movie_nfo_files)}: {nfo_file}")
                try:
                    # Extract movie info from file path
                    # Example: /media/Movies/movies/Knives Out (2019) [imdb-tt8946378]/movie.nfo
                    movie_dir = os.path.dirname(nfo_file)
                    movie_folder_name = os.path.basename(movie_dir)
                    
                    # Extract IMDb ID from NFO content
                    imdb_id = extract_imdb_from_nfo_content(nfo_file, is_episode=False, verbose_logging=False)
                    
                    # Clean movie title (remove year and imdb parts)
                    clean_movie_title = re.sub(r'\s*\(\d{4}\)\s*\[imdb-[^]]+\]', '', movie_folder_name).strip()
                    
                    # Log detailed movie information
                    if imdb_id != "unknown":
                        print(f"✅ Found IMDb {imdb_id} for movie: {clean_movie_title} ({movie_folder_name})")
                    else:
                        print(f"❌ No IMDb ID found for movie: {clean_movie_title} ({movie_folder_name})")
                        print(f"   📁 Path: {movie_dir}")
                        print(f"   📄 NFO: {os.path.basename(nfo_file)}")
                    
                    missing_items["movies"].append({
                        "imdb_id": imdb_id,
                        "title": clean_movie_title,
                        "path": movie_dir,
                        "dateadded": None,
                        "nfo_path": nfo_file,
                        "reason": "NFO missing dateadded element (filesystem scan)"
                    })
                except Exception as e:
                    print(f"⚠️ Error parsing movie NFO file path {nfo_file}: {e}")
                    continue
            
            # Database lookup to get actual dateadded values for missing items
            _log("DEBUG", "Looking up dateadded values from database for missing items...")
            
            # Enhance episodes with database data
            episodes_with_dates = 0
            episodes_missing_db = 0
            
            for episode in missing_items["episodes"]:
                if episode["imdb_id"] != "unknown":
                    try:
                        with db.get_connection() as conn:
                            cursor = conn.cursor()
                            cursor.execute("""
                                SELECT dateadded, source
                                FROM episodes 
                                WHERE imdb_id = %s AND season = %s AND episode = %s
                                LIMIT 1
                            """, (episode["imdb_id"], episode["season"], episode["episode"]))
                            
                            result = cursor.fetchone()
                            if result:
                                episode["dateadded"] = result["dateadded"]
                                episode["source"] = result.get("source", "database")
                                episodes_with_dates += 1
                                print(f"✅ Found database date for {episode['imdb_id']} S{episode['season']:02d}E{episode['episode']:02d}: {result['dateadded']}")
                            else:
                                episodes_missing_db += 1
                                # Try to find other episodes from same series to estimate date
                                cursor.execute("""
                                    SELECT dateadded, season, episode
                                    FROM episodes 
                                    WHERE imdb_id = %s AND dateadded IS NOT NULL
                                    ORDER BY season DESC, episode DESC
                                    LIMIT 3
                                """, (episode["imdb_id"],))
                                
                                similar_episodes = cursor.fetchall()
                                if similar_episodes:
                                    latest_date = similar_episodes[0]["dateadded"]
                                    episode["dateadded"] = latest_date
                                    episode["source"] = f"estimated_from_series_latest"
                                    print(f"🔮 Estimated date for {episode['imdb_id']} S{episode['season']:02d}E{episode['episode']:02d} from latest episode: {latest_date}")
                                else:
                                    # Use NFO file modification time as fallback
                                    try:
                                        import os
                                        from datetime import datetime
                                        if os.path.exists(episode["nfo_path"]):
                                            file_mtime = os.path.getmtime(episode["nfo_path"])
                                            file_date = datetime.fromtimestamp(file_mtime)
                                            episode["dateadded"] = file_date
                                            episode["source"] = "nfo_file_mtime"
                                            print(f"📅 Using NFO file date for {episode['imdb_id']} S{episode['season']:02d}E{episode['episode']:02d}: {file_date}")
                                        else:
                                            print(f"❌ No fallback date available for {episode['imdb_id']} S{episode['season']:02d}E{episode['episode']:02d}")
                                    except Exception as fallback_error:
                                        print(f"⚠️ Fallback date lookup failed for {episode['imdb_id']}: {fallback_error}")
                    except Exception as e:
                        print(f"⚠️ Database lookup failed for episode {episode['imdb_id']}: {e}")
            
            # Enhance movies with database data  
            movies_with_dates = 0
            movies_missing_db = 0
            
            for movie in missing_items["movies"]:
                if movie["imdb_id"] != "unknown":
                    try:
                        with db.get_connection() as conn:
                            cursor = conn.cursor()
                            cursor.execute("""
                                SELECT dateadded, source
                                FROM movies 
                                WHERE imdb_id = %s
                                LIMIT 1
                            """, (movie["imdb_id"],))
                            
                            result = cursor.fetchone()
                            if result:
                                movie["dateadded"] = result["dateadded"]
                                movie["source"] = result.get("source", "database")
                                movies_with_dates += 1
                                print(f"✅ Found database date for movie {movie['imdb_id']}: {result['dateadded']}")
                            else:
                                movies_missing_db += 1
                                # Use NFO file modification time as fallback for movies
                                try:
                                    import os
                                    from datetime import datetime
                                    if os.path.exists(movie["nfo_path"]):
                                        file_mtime = os.path.getmtime(movie["nfo_path"])
                                        file_date = datetime.fromtimestamp(file_mtime)
                                        movie["dateadded"] = file_date
                                        movie["source"] = "nfo_file_mtime"
                                        print(f"📅 Using NFO file date for movie {movie['imdb_id']}: {file_date}")
                                    else:
                                        print(f"❌ No fallback date available for movie {movie['imdb_id']}")
                                except Exception as fallback_error:
                                    print(f"⚠️ Fallback date lookup failed for movie {movie['imdb_id']}: {fallback_error}")
                    except Exception as e:
                        print(f"⚠️ Database lookup failed for movie {movie['imdb_id']}: {e}")
            
            # Print summary statistics
            total_episodes = len(missing_items["episodes"])
            total_movies = len(missing_items["movies"])
            print(f"📊 Database lookup summary:")
            print(f"   Episodes: {episodes_with_dates}/{total_episodes} found in DB, {episodes_missing_db} missing from DB")
            print(f"   Movies: {movies_with_dates}/{total_movies} found in DB, {movies_missing_db} missing from DB")
            
            # Calculate comprehensive statistics
            total_nfo_files_missing = len(missing_tv_nfo_files) + len(missing_movie_nfo_files)
            total_with_imdb_and_db = len(missing_items["episodes"]) + len(missing_items["movies"])
            
            print(f"✅ NFO repair scan complete:")
            print(f"   📄 {total_nfo_files_missing} NFO files missing dateadded elements")
            print(f"   🎬 {len(missing_tv_nfo_files)} TV episodes, {len(missing_movie_nfo_files)} movies")
            _log("DEBUG", f"{total_with_imdb_and_db} items with IMDb IDs found in database (can be fixed)")
            
            return {
                "status": "success",
                "total_missing": total_with_imdb_and_db,  # Items that can be fixed
                "total_nfo_files_missing": total_nfo_files_missing,  # All NFO files missing dateadded
                "episodes_missing": len(missing_items["episodes"]),
                "movies_missing": len(missing_items["movies"]),
                "tv_nfo_files_missing": len(missing_tv_nfo_files),
                "movie_nfo_files_missing": len(missing_movie_nfo_files),
                "total_tv_files_checked": total_tv_files_checked,
                "total_movie_files_checked": total_movie_files_checked,
                "missing_items": missing_items,
                "statistics": {
                    "nfo_files_scanned": {
                        "tv": total_tv_files_checked,
                        "movies": total_movie_files_checked,
                        "total": total_tv_files_checked + total_movie_files_checked
                    },
                    "nfo_files_missing_dateadded": {
                        "tv": len(missing_tv_nfo_files),
                        "movies": len(missing_movie_nfo_files),
                        "total": total_nfo_files_missing
                    },
                    "items_with_imdb_and_database": {
                        "tv": len(missing_items["episodes"]),
                        "movies": len(missing_items["movies"]),
                        "total": total_with_imdb_and_db
                    }
                }
            }
            
        except Exception as e:
            print(f"❌ Error during NFO repair scan: {str(e)}")
            raise HTTPException(status_code=500, detail=f"NFO repair scan failed: {str(e)}")

    @app.get("/admin/nfo-repair-scan")
    async def _nfo_repair_scan():
        return await nfo_repair_scan()

    async def nfo_repair_fix():
        """Fix missing dateadded elements in NFO files using database values"""
        import os
        import xml.etree.ElementTree as ET
        from datetime import datetime
        
        config = dependencies.get("config")
        db = dependencies.get("db")
        nfo_manager = dependencies.get("nfo_manager")
        
        if not config or not db:
            raise HTTPException(status_code=500, detail=f"Dependencies not available")
        
        print("🔧 Starting NFO repair fix process from core container")
        
        # First, run the scan to identify missing items
        scan_result = await nfo_repair_scan()
        if scan_result["status"] != "success":
            return {"status": "error", "message": "Scan failed"}
        
        missing_items = scan_result["missing_items"]
        total_episodes = len(missing_items["episodes"])
        total_movies = len(missing_items["movies"])
        
        _log("DEBUG", f"Found {total_episodes} episodes and {total_movies} movies to fix")
        
        fixed_count = 0
        failed_count = 0
        results = []
        
        # Fix episodes
        for episode in missing_items["episodes"]:
            if episode.get("dateadded") and episode.get("imdb_id") != "unknown":
                try:
                    nfo_path = episode["nfo_path"]
                    dateadded_value = episode["dateadded"]
                    
                    # Format dateadded for NFO file
                    if isinstance(dateadded_value, str):
                        # Parse string datetime  
                        dt = datetime.fromisoformat(dateadded_value.replace('Z', '+00:00'))
                    else:
                        dt = dateadded_value
                    
                    # Format as NFO expects: 2024-10-15 12:34:56
                    nfo_dateadded = dt.strftime('%Y-%m-%d %H:%M:%S')
                    
                    # Read and modify NFO file
                    if os.path.exists(nfo_path):
                        tree = ET.parse(nfo_path)
                        root = tree.getroot()
                        
                        # Remove existing dateadded element if present
                        existing = root.find("dateadded")
                        if existing is not None:
                            root.remove(existing)
                        
                        # Add new dateadded element
                        dateadded_elem = ET.SubElement(root, "dateadded")
                        dateadded_elem.text = nfo_dateadded
                        
                        # Add source attribution (similar to what Chronarr normally adds)
                        # Check if source element exists, if not create it
                        source_elem = root.find("source")
                        if source_elem is None:
                            source_elem = ET.SubElement(root, "source")
                        source_elem.text = f"Chronarr repair - {episode.get('source', 'database')}"
                        
                        # Add addedby attribution if not present
                        addedby_elem = root.find("addedby")
                        if addedby_elem is None:
                            addedby_elem = ET.SubElement(root, "addedby")
                        addedby_elem.text = "Chronarr"
                        
                        # Write back to file
                        tree.write(nfo_path, encoding='utf-8', xml_declaration=True)
                        
                        # VERIFY the write was successful by re-reading the file
                        try:
                            verify_tree = ET.parse(nfo_path)
                            verify_root = verify_tree.getroot()
                            verify_dateadded = verify_root.find("dateadded")
                            
                            if verify_dateadded is not None and verify_dateadded.text and verify_dateadded.text.strip():
                                # Verification successful
                                fixed_count += 1
                                results.append({
                                    "type": "episode",
                                    "imdb_id": episode["imdb_id"], 
                                    "season": episode["season"],
                                    "episode": episode["episode"],
                                    "nfo_path": nfo_path,
                                    "dateadded": nfo_dateadded,
                                    "verified_dateadded": verify_dateadded.text.strip(),
                                    "status": "fixed_and_verified"
                                })
                                print(f"✅ Fixed and verified episode {episode['imdb_id']} S{episode['season']:02d}E{episode['episode']:02d}")
                            else:
                                # Verification failed - dateadded missing after write
                                failed_count += 1
                                results.append({
                                    "type": "episode",
                                    "imdb_id": episode["imdb_id"], 
                                    "season": episode["season"],
                                    "episode": episode["episode"],
                                    "nfo_path": nfo_path,
                                    "dateadded": nfo_dateadded,
                                    "status": "write_failed_verification"
                                })
                                print(f"❌ Write verification FAILED for episode {episode['imdb_id']} S{episode['season']:02d}E{episode['episode']:02d} - dateadded not found after write")
                        except Exception as verify_error:
                            # Verification failed due to parse error
                            failed_count += 1
                            results.append({
                                "type": "episode",
                                "imdb_id": episode["imdb_id"], 
                                "season": episode["season"],
                                "episode": episode["episode"],
                                "nfo_path": nfo_path,
                                "status": "verification_parse_error",
                                "error": str(verify_error)
                            })
                            print(f"❌ Verification parse error for episode {episode['imdb_id']} S{episode['season']:02d}E{episode['episode']:02d}: {verify_error}")
                    else:
                        failed_count += 1
                        print(f"❌ NFO file not found: {nfo_path}")
                        
                except Exception as e:
                    failed_count += 1
                    print(f"❌ Failed to fix episode {episode.get('imdb_id', 'unknown')}: {e}")
        
        # Fix movies
        for movie in missing_items["movies"]:
            if movie.get("dateadded") and movie.get("imdb_id") != "unknown":
                try:
                    nfo_path = movie["nfo_path"]
                    dateadded_value = movie["dateadded"]
                    
                    # Format dateadded for NFO file
                    if isinstance(dateadded_value, str):
                        dt = datetime.fromisoformat(dateadded_value.replace('Z', '+00:00'))
                    else:
                        dt = dateadded_value
                    
                    nfo_dateadded = dt.strftime('%Y-%m-%d %H:%M:%S')
                    
                    # Read and modify NFO file
                    if os.path.exists(nfo_path):
                        tree = ET.parse(nfo_path)
                        root = tree.getroot()
                        
                        # Remove existing dateadded element if present
                        existing = root.find("dateadded")
                        if existing is not None:
                            root.remove(existing)
                        
                        # Add new dateadded element
                        dateadded_elem = ET.SubElement(root, "dateadded")
                        dateadded_elem.text = nfo_dateadded
                        
                        # Add source attribution (similar to what Chronarr normally adds)
                        source_elem = root.find("source")
                        if source_elem is None:
                            source_elem = ET.SubElement(root, "source")
                        source_elem.text = f"Chronarr repair - {movie.get('source', 'database')}"
                        
                        # Add addedby attribution if not present
                        addedby_elem = root.find("addedby")
                        if addedby_elem is None:
                            addedby_elem = ET.SubElement(root, "addedby")
                        addedby_elem.text = "Chronarr"
                        
                        # Write back to file
                        tree.write(nfo_path, encoding='utf-8', xml_declaration=True)
                        
                        # VERIFY the write was successful by re-reading the file
                        try:
                            verify_tree = ET.parse(nfo_path)
                            verify_root = verify_tree.getroot()
                            verify_dateadded = verify_root.find("dateadded")
                            
                            if verify_dateadded is not None and verify_dateadded.text and verify_dateadded.text.strip():
                                # Verification successful
                                fixed_count += 1
                                results.append({
                                    "type": "movie",
                                    "imdb_id": movie["imdb_id"],
                                    "title": movie["title"],
                                    "nfo_path": nfo_path,
                                    "dateadded": nfo_dateadded,
                                    "verified_dateadded": verify_dateadded.text.strip(),
                                    "status": "fixed_and_verified"
                                })
                                print(f"✅ Fixed and verified movie {movie['imdb_id']} ({movie['title']})")
                            else:
                                # Verification failed - dateadded missing after write
                                failed_count += 1
                                results.append({
                                    "type": "movie",
                                    "imdb_id": movie["imdb_id"],
                                    "title": movie["title"],
                                    "nfo_path": nfo_path,
                                    "dateadded": nfo_dateadded,
                                    "status": "write_failed_verification"
                                })
                                print(f"❌ Write verification FAILED for movie {movie['imdb_id']} ({movie['title']}) - dateadded not found after write")
                        except Exception as verify_error:
                            # Verification failed due to parse error
                            failed_count += 1
                            results.append({
                                "type": "movie",
                                "imdb_id": movie["imdb_id"],
                                "title": movie["title"],
                                "nfo_path": nfo_path,
                                "status": "verification_parse_error",
                                "error": str(verify_error)
                            })
                            print(f"❌ Verification parse error for movie {movie['imdb_id']} ({movie['title']}): {verify_error}")
                    else:
                        failed_count += 1
                        print(f"❌ NFO file not found: {nfo_path}")
                        
                except Exception as e:
                    failed_count += 1
                    print(f"❌ Failed to fix movie {movie.get('imdb_id', 'unknown')}: {e}")
        
        print(f"✅ NFO repair fix complete: {fixed_count} fixed, {failed_count} failed")
        
        # Final summary with detailed statistics
        verification_summary = {
            "fixed_and_verified": sum(1 for r in results if r.get("status") == "fixed_and_verified"),
            "write_failed_verification": sum(1 for r in results if r.get("status") == "write_failed_verification"),
            "verification_parse_error": sum(1 for r in results if r.get("status") == "verification_parse_error")
        }
        
        print(f"📊 Final summary: {fixed_count} fixed, {failed_count} failed")
        print(f"   ✅ Verified successful: {verification_summary['fixed_and_verified']}")
        print(f"   ❌ Write verification failed: {verification_summary['write_failed_verification']}")
        print(f"   ⚠️ Verification parse errors: {verification_summary['verification_parse_error']}")
        
        return {
            "status": "success",
            "total_processed": total_episodes + total_movies,
            "fixed_count": fixed_count,
            "failed_count": failed_count,
            "verification_summary": verification_summary,
            "results": results[:20]  # Show first 20 for UI
        }

    @app.post("/admin/nfo-repair-fix")
    async def _nfo_repair_fix():
        return await nfo_repair_fix()

    @app.get("/admin/missing-imdb")
    async def get_missing_imdb():
        """Get items missing IMDb IDs for manual review"""
        config = dependencies.get("config")
        db = dependencies.get("db")
        
        if not config or not db:
            raise HTTPException(status_code=500, detail="Dependencies not available")
        
        print("📋 Retrieving missing IMDb items from core container")
        
        try:
            # Get missing items by type
            missing_tv = db.get_missing_imdb_items(media_type="tv", resolved=False)
            missing_movies = db.get_missing_imdb_items(media_type="movie", resolved=False)
            
            # Format for web interface
            missing_items = []
            
            for item in missing_tv:
                missing_items.append({
                    "id": item["id"],
                    "type": "TV Series",
                    "folder_name": item["folder_name"],
                    "file_path": item["file_path"],
                    "discovered_at": item["discovered_at"].isoformat() if item["discovered_at"] else None,
                    "last_checked": item["last_checked"].isoformat() if item["last_checked"] else None,
                    "check_count": item["check_count"],
                    "notes": item["notes"]
                })
            
            for item in missing_movies:
                missing_items.append({
                    "id": item["id"],
                    "type": "Movie",
                    "folder_name": item["folder_name"],
                    "file_path": item["file_path"],
                    "discovered_at": item["discovered_at"].isoformat() if item["discovered_at"] else None,
                    "last_checked": item["last_checked"].isoformat() if item["last_checked"] else None,
                    "check_count": item["check_count"],
                    "notes": item["notes"]
                })
            
            print(f"✅ Found {len(missing_tv)} TV series and {len(missing_movies)} movies missing IMDb IDs")
            
            return {
                "status": "success",
                "missing_items": missing_items,
                "summary": {
                    "total_missing": len(missing_items),
                    "tv_series": len(missing_tv),
                    "movies": len(missing_movies)
                }
            }
            
        except Exception as e:
            print(f"❌ Error retrieving missing IMDb items: {e}")
            return {
                "status": "error",
                "message": f"Failed to retrieve missing IMDb items: {str(e)}"
            }

    # ---------------------------
    # Emby Plugin Support
    # ---------------------------

    @app.get("/emby/changelog")
    async def _emby_changelog():
        """Serve the Emby plugin changelog from the bundled CHANGELOG.md."""
        import os
        from fastapi.responses import PlainTextResponse
        changelog_path = os.path.join(
            os.path.dirname(os.path.dirname(__file__)), "Emby-DLL", "CHANGELOG.md"
        )
        if os.path.exists(changelog_path):
            with open(changelog_path, "r", encoding="utf-8") as f:
                return PlainTextResponse(f.read(), media_type="text/markdown; charset=utf-8")
        return PlainTextResponse("Changelog not found.", status_code=404)

    # ---------------------------
    # Core API - No Web Interface
    # ---------------------------

    @app.get("/")
    async def _core_info():
        """Core container API information - Web interface on separate container"""
        import os
        # Get configured web port from environment or config
        web_port = os.environ.get("WEB_EXTERNAL_PORT",
                  getattr(dependencies.get("config", None), "web_api_port", "8081"))
        # Get version from dependencies
        version = dependencies.get("version", "unknown")

        return {
            "service": "Chronarr Core Processing Engine",
            "version": version,
            "message": f"Web interface available on separate container (port {web_port})",
            "api_endpoints": {
                "health": "/health",
                "webhooks": "/webhook/*",
                "manual_scans": "/manual/*",
                "database": "/database/*",
                "api_docs": "/docs"
            }
        }