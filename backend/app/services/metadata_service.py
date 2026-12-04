"""Unified Metadata Service for StreamX.

Coordinates filename parsing, provider searches, confidence scoring,
entity deduplication/caching, taxonomy classification, manual overrides,
series-wide linking, and backfill.
"""

import asyncio
import json
import re
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import AsyncSessionLocal
from app.db.models import (
    Media,
    MediaTaxonomy,
    MetadataEntity,
    MetadataJob,
    MetadataJobStatus,
    MetadataStatus,
    TelegramTransfer,
    utc_now,
)
from app.services.confidence_scorer import calculate_match_confidence, normalize_title_for_comparison, rank_candidates
from app.services.metadata_providers.base import CandidateMatch, CanonicalMetadata
from app.services.metadata_providers.tmdb import tmdb_provider
from app.services.metadata_providers.anilist import anilist_provider
from app.services.thumbnail_service import thumbnail_service
from app.utils.filename_parser import ParsedMedia, parse_filename
from app.utils.image_resolver import get_media_backdrop_url, get_media_poster_url
from app.utils.logging import log_event, logger
from app.utils.media_classifier import classify_media, has_anime_signals, has_episodic_signals, is_media_file



class MetadataService:
    def __init__(self):
        self.provider = tmdb_provider
        self.anilist_provider = anilist_provider

    async def _trigger_snapshot_export(self) -> None:
        """Helper to invoke catalog snapshot export non-blockingly."""
        try:
            from pathlib import Path
            import sys
            repo_root = Path(__file__).resolve().parent.parent.parent.parent
            if str(repo_root) not in sys.path:
                sys.path.insert(0, str(repo_root))
            from scripts.export_snapshot import export_catalog_snapshot
            await export_catalog_snapshot()
            import os
            if os.getenv("TESTING", "").lower() not in ("1", "true", "yes"):
                from app.workers.transfer_worker import transfer_worker
                await transfer_worker.broadcast_catalog_to_edge()
        except Exception as ex:
            logger.debug(f"Catalog snapshot trigger note: {ex}")

    async def enqueue_media_for_enrichment(self, media_id: int, session: Optional[AsyncSession] = None) -> MetadataJob:
        """Create or schedule a metadata job for a given media row."""
        close_session = False
        if session is None:
            session = AsyncSessionLocal()
            close_session = True

        try:
            # Check if active job already exists
            stmt = select(MetadataJob).where(
                MetadataJob.media_id == media_id,
                MetadataJob.status.in_([MetadataJobStatus.PENDING, MetadataJobStatus.PROCESSING]),
            )
            res = await session.execute(stmt)
            existing_job = res.scalar_one_or_none()
            if existing_job:
                return existing_job

            job = MetadataJob(
                media_id=media_id,
                status=MetadataJobStatus.PENDING,
                attempt_count=0,
                scheduled_at=utc_now(),
            )
            session.add(job)
            await session.commit()
            await session.refresh(job)
            log_event("METADATA_JOB_ENQUEUED", media_id=media_id, job_id=job.id)
            return job
        finally:
            if close_session:
                await session.close()

    async def get_or_create_metadata_entity(
        self, details: CanonicalMetadata, taxonomy: MediaTaxonomy, session: AsyncSession
    ) -> MetadataEntity:
        """Deduplicate metadata entities: reuse existing entity if provider_id already cataloged.

        If the existing entity has stale or missing fields (poster, backdrop, title, overview,
        genres, rating), update them from the fresh provider details so all media items
        linked to this entity immediately benefit from the corrected data.
        """
        stmt = select(MetadataEntity).where(
            MetadataEntity.provider == details.provider,
            MetadataEntity.provider_id == details.provider_id,
        )
        res = await session.execute(stmt)
        entity = res.scalars().first()

        orig_lang = None
        countries = []
        if details.raw_metadata and isinstance(details.raw_metadata, dict):
            orig_lang = details.raw_metadata.get("original_language")
            c = details.raw_metadata.get("origin_country", [])
            if isinstance(c, list):
                countries = c
            elif isinstance(c, str):
                countries = [c]

        if entity:
            # Update any stale or missing fields so existing entity stays canonical.
            updated = False
            if details.poster_path and not entity.poster_path:
                entity.poster_path = details.poster_path
                updated = True
            if details.backdrop_path and not entity.backdrop_path:
                entity.backdrop_path = details.backdrop_path
                updated = True
            if details.title and (not entity.title or entity.title == "Unknown"):
                entity.title = details.title
                updated = True
            if details.original_title and not entity.original_title:
                entity.original_title = details.original_title
                updated = True
            if details.overview and not entity.overview:
                entity.overview = details.overview
                updated = True
            if details.rating is not None and entity.rating is None:
                entity.rating = details.rating
                updated = True
            if details.runtime is not None and entity.runtime is None:
                entity.runtime = details.runtime
                updated = True
            if details.genres and not entity.genres_json:
                entity.genres_json = json.dumps(details.genres)
                updated = True
            if orig_lang and not entity.original_language:
                entity.original_language = orig_lang
                updated = True
            if countries and not entity.origin_country:
                entity.origin_country = ",".join(countries)
                updated = True
            if updated:
                log_event(
                    "METADATA_ENTITY_UPDATED",
                    provider_id=details.provider_id,
                    entity_id=entity.id,
                    title=entity.title,
                )
            return entity

        entity = MetadataEntity(
            provider=details.provider,
            provider_id=details.provider_id,
            media_type=details.media_type,
            category=taxonomy.value,
            title=details.title,
            original_title=details.original_title,
            release_date=details.release_date,
            release_year=details.release_year,
            overview=details.overview,
            poster_path=details.poster_path,
            backdrop_path=details.backdrop_path,
            rating=details.rating,
            runtime=details.runtime,
            genres_json=json.dumps(details.genres),
            original_language=orig_lang,
            origin_country=",".join(countries) if countries else None,
            metadata_json=json.dumps(details.raw_metadata),
        )
        session.add(entity)
        await session.flush()
        log_event(
            "METADATA_ENTITY_CREATED",
            provider_id=details.provider_id,
            title=details.title,
            entity_id=entity.id,
            taxonomy=taxonomy.value,
        )
        return entity

    async def process_media_metadata(self, media_id: int) -> bool:
        """Execute enrichment pipeline for a single media item."""
        async with AsyncSessionLocal() as session:
            media = await session.get(Media, media_id)
            if not media:
                logger.warning(f"Media #{media_id} not found for metadata processing.")
                return False

            if media.metadata_locked:
                log_event("METADATA_PROCESSING_SKIPPED_LOCKED", media_id=media_id)
                return True

            # If not a media file (e.g. document, archive), skip enrichment
            if not is_media_file(media.filename, media.mime_type):
                media.category = "Other"
                media.media_type = MediaTaxonomy.OTHER.value
                media.metadata_status = MetadataStatus.NOT_FOUND
                await session.commit()
                return True

            media.metadata_status = MetadataStatus.PROCESSING
            await session.commit()

        parsed = parse_filename(media.filename)
        log_event(
            "FILENAME_PARSED",
            media_id=media_id,
            raw=media.filename,
            title=parsed.clean_title,
            year=parsed.year,
            type=parsed.media_type,
            season=parsed.season,
            episode=parsed.episode,
        )

        anime_hint = has_anime_signals(parsed, raw_filename=media.filename)
        episodic_hint = (
            parsed.episode is not None
            or parsed.season is not None
            or parsed.media_type == "tv"
            or has_episodic_signals(parsed, raw_filename=media.filename)
        )
        if episodic_hint:
            parsed.media_type = "tv"

        # Whenever something has text like s1 or ep1, or anime signals, query both AniList and TMDB TV
        providers = [self.anilist_provider, self.provider] if (anime_hint or episodic_hint) else [self.provider]
        providers = [provider for provider in providers if provider.is_configured()]
        if not providers:
            logger.info("Metadata providers are not configured. Marking media as RETRYING.")
            async with AsyncSessionLocal() as session:
                m = await session.get(Media, media_id)
                if m and not m.metadata_locked:
                    m.metadata_status = MetadataStatus.RETRYING
                    await session.commit()
            return False

        try:
            # Check if another episode in this library has already established canonical metadata for this series.
            # This prevents short/truncated filenames (e.g. "S01-01 The Daily Life") from erroneously matching
            # a different popular show (like "The Daily Life of the Immortal King") when a sibling episode
            # already established the true series identity.
            best_cand, confidence, status_str = None, 0.0, "NOT_FOUND"
            current_series_key = self.get_series_key(media.filename)
            async with AsyncSessionLocal() as session:
                s_stmt = select(Media).where(
                    Media.id != media_id,
                    Media.metadata_entity_id.isnot(None),
                    Media.metadata_status.in_([MetadataStatus.MATCHED, MetadataStatus.MANUAL]),
                )
                s_res = await session.execute(s_stmt)
                siblings = s_res.scalars().all()
                for sib in siblings:
                    sib_key = sib.series_key or self.get_series_key(sib.filename)
                    is_match = (
                        (sib_key and current_series_key and (sib_key == current_series_key or sib_key.startswith(current_series_key) or current_series_key.startswith(sib_key)))
                        or self.titles_match_as_siblings(media.filename, sib.filename)
                    )
                    if is_match:
                        sib_entity = await session.get(MetadataEntity, sib.metadata_entity_id)
                        if sib_entity:
                            from app.services.metadata_providers.base import CandidateMatch
                            clean_words = len(parsed.clean_title.split())
                            sib_words = len(sib_entity.title.split())
                            # If sibling has a longer/more specific title, or was manually locked,
                            # or current query is short (<= 3 words), immediately adopt the sibling's canonical entity!
                            if sib_words >= clean_words or sib.metadata_locked or clean_words <= 3:
                                best_cand = CandidateMatch(
                                    provider=sib_entity.provider,
                                    provider_id=sib_entity.provider_id,
                                    title=sib_entity.title,
                                    media_type=sib_entity.media_type,
                                    release_year=sib_entity.release_year,
                                    poster_path=sib_entity.poster_path,
                                    rating=sib_entity.rating,
                                    overview=sib_entity.overview,
                                )
                                confidence = 0.99
                                status_str = "MATCHED"
                                log_event(
                                    "METADATA_LIBRARY_SIBLING_PREMATCH",
                                    media_id=media_id,
                                    sibling_id=sib.id,
                                    canonical_title=sib_entity.title,
                                )
                                break

            query_variants = [parsed.clean_title]
            candidates_by_id = {}
            if status_str != "MATCHED":
                # Search the parser's canonical title first. If that is not a clear
                # match, try a small set of deterministic variants and rank the combined
                # candidate pool once. Never let a noisy Telegram filename force a
                # single weak result into the library.
                query_variants = []
                collapsed_repeat = re.sub(r"([a-zA-Z])\1{2,}", r"\1\1", parsed.clean_title)
                single_repeat = re.sub(r"([a-zA-Z])\1{2,}", r"\1", parsed.clean_title)
                for query in (
                    parsed.clean_title,
                    collapsed_repeat,
                    single_repeat,
                    re.sub(r"[^\w\s]", " ", parsed.clean_title),
                    re.sub(r"\s+", " ", parsed.clean_title).strip(),
                ):
                    query = query.strip()
                    if query and query.casefold() not in {q.casefold() for q in query_variants}:
                        query_variants.append(query)

                for provider in providers:
                    for index, query in enumerate(query_variants[:4]):
                        found = await provider.search(
                            query=query,
                            year=parsed.year,
                            media_type=parsed.media_type,
                        )
                        for candidate in found:
                            key = (candidate.provider, candidate.media_type, str(candidate.provider_id))
                            existing = candidates_by_id.get(key)
                            if existing is None or calculate_match_confidence(parsed, candidate) > calculate_match_confidence(parsed, existing):
                                candidates_by_id[key] = candidate

                        best_cand, confidence, status_str = rank_candidates(parsed, list(candidates_by_id.values()))

                        # Prefer an exact canonical title over a near-title search collision.
                        # An exact title (or exact original title) with compatible type/year
                        # is stronger identity evidence than a fuzzy runner-up. Artwork is not
                        # part of this decision; get_details below is allowed to fill it in.
                        if best_cand and status_str == "LOW_CONFIDENCE":
                            parsed_title = normalize_title_for_comparison(parsed.clean_title)
                            candidate_titles = {
                                normalize_title_for_comparison(best_cand.title),
                                normalize_title_for_comparison(best_cand.original_title or ""),
                            } - {""}
                            exact_title = bool(parsed_title and parsed_title in candidate_titles)
                            year_compatible = (
                                not parsed.year
                                or not best_cand.release_year
                                or abs(parsed.year - best_cand.release_year) <= 1
                            )
                            type_compatible = parsed.media_type == best_cand.media_type
                            if exact_title and year_compatible and type_compatible and confidence >= 0.80:
                                status_str = "MATCHED"
                                confidence = max(confidence, 0.90)
                                log_event(
                                    "METADATA_EXACT_TITLE_OVERRIDE",
                                    media_id=media_id,
                                    candidate_title=best_cand.title,
                                    confidence=confidence,
                                )

                        # Keep searching the second catalogue unless the first result
                        # is strong (artwork is resolved in get_details or preserved from best_cand).
                        if status_str == "MATCHED" and confidence >= 0.88:
                            break
                    if status_str == "MATCHED" and confidence >= 0.88:
                        break

            # If still not matched or low confidence, check if any library sibling episode
            # from the same series has already established a canonical entity.
            if status_str != "MATCHED":
                current_series_key = self.get_series_key(media.filename)
                async with AsyncSessionLocal() as session:
                    s_stmt = select(Media).where(
                        Media.id != media_id,
                        Media.metadata_entity_id.isnot(None),
                        Media.metadata_status.in_([MetadataStatus.MATCHED, MetadataStatus.MANUAL]),
                    )
                    s_res = await session.execute(s_stmt)
                    siblings = s_res.scalars().all()
                    for sib in siblings:
                        sib_key = self.get_series_key(sib.filename)
                        is_match = (
                            (sib_key and current_series_key and (sib_key == current_series_key or sib_key.startswith(current_series_key) or current_series_key.startswith(sib_key)))
                            or self.titles_match_as_siblings(media.filename, sib.filename)
                        )
                        if is_match:
                            sib_entity = await session.get(MetadataEntity, sib.metadata_entity_id)
                            if sib_entity:
                                cand_key = (sib_entity.provider, sib_entity.media_type, str(sib_entity.provider_id))
                                if cand_key in candidates_by_id:
                                    best_cand = candidates_by_id[cand_key]
                                else:
                                    from app.services.metadata_providers.base import CandidateMatch
                                    best_cand = CandidateMatch(
                                        provider=sib_entity.provider,
                                        provider_id=sib_entity.provider_id,
                                        title=sib_entity.title,
                                        media_type=sib_entity.media_type,
                                        release_year=sib_entity.release_year,
                                        poster_path=sib_entity.poster_path,
                                        rating=sib_entity.rating,
                                        overview=sib_entity.overview,
                                    )
                                confidence = 0.98
                                status_str = "MATCHED"
                                log_event(
                                    "METADATA_LIBRARY_SIBLING_MATCH",
                                    media_id=media_id,
                                    sibling_id=sib.id,
                                    canonical_title=sib_entity.title,
                                )
                                break

            # Conditional Telegram Thumbnail OCR Analysis
            if status_str != "MATCHED" and thumbnail_service.should_trigger_analysis(
                parsed_title=parsed.clean_title,
                parsing_confidence=getattr(parsed, "parsing_confidence", 1.0),
                is_truncated=getattr(parsed, "is_truncated", False),
                candidate_count=len(candidates_by_id),
                best_confidence=confidence,
                is_ambiguous=getattr(parsed, "is_ambiguous", False),
            ):
                log_event("METADATA_THUMBNAIL_RETRIEVAL_STARTED", media_id=media_id)
                transfer = None
                async with AsyncSessionLocal() as session:
                    t_stmt = select(TelegramTransfer).where(TelegramTransfer.filename == media.filename)
                    t_res = await session.execute(t_stmt)
                    transfer = t_res.scalar_one_or_none()

                if transfer:
                    thumb_bytes = await thumbnail_service.retrieve_telegram_thumbnail_bytes(
                        chat_id=transfer.telegram_chat_id,
                        message_id=transfer.telegram_message_id,
                        file_id=transfer.telegram_file_id,
                    )
                    if thumb_bytes:
                        evidence = thumbnail_service.analyze_image_bytes(thumb_bytes)
                        if evidence.candidate_titles:
                            for ocr_title in evidence.candidate_titles[:2]:
                                if ocr_title and ocr_title.casefold() not in {q.casefold() for q in query_variants}:
                                    query_variants.append(ocr_title)
                                    for provider in providers:
                                        found = await provider.search(
                                            query=ocr_title,
                                            year=parsed.year,
                                            media_type=parsed.media_type,
                                        )
                                        for candidate in found:
                                            key = (candidate.provider, candidate.media_type, str(candidate.provider_id))
                                            existing = candidates_by_id.get(key)
                                            if existing is None or calculate_match_confidence(parsed, candidate) > calculate_match_confidence(parsed, existing):
                                                candidates_by_id[key] = candidate
                            best_cand, confidence, status_str = rank_candidates(parsed, list(candidates_by_id.values()))

            log_event(
                "METADATA_CANDIDATES_RANKED",
                media_id=media_id,
                query_count=min(len(query_variants), 3),
                candidate_count=len(candidates_by_id),
                best_title=best_cand.title if best_cand else None,
                confidence=confidence,
                match_status=status_str,
            )

            async with AsyncSessionLocal() as session:
                m = await session.get(Media, media_id)
                if not m or m.metadata_locked:
                    return True

                # Synchronize parsed technical fields if empty
                if m.season is None and parsed.season is not None:
                    m.season = parsed.season
                if m.episode is None and parsed.episode is not None:
                    m.episode = parsed.episode
                if not m.quality and parsed.quality:
                    m.quality = parsed.quality
                if not m.release_group and parsed.release_group:
                    m.release_group = parsed.release_group

                if not best_cand or status_str != "MATCHED":
                    # Do not attach a speculative entity: a wrong poster/title
                    # is worse than temporarily showing a clean filename fallback.
                    taxonomy, cat = classify_media(parsed, None, raw_filename=m.filename, mime_type=m.mime_type)
                    m.category = cat
                    m.media_type = taxonomy.value

                    m.metadata_status = (
                        MetadataStatus.LOW_CONFIDENCE
                        if best_cand is not None
                        else MetadataStatus.NOT_FOUND
                    )
                    m.metadata_confidence = confidence
                    if not m.series_key:
                        m.series_key = self.get_series_key(m.filename, None)
                    await session.commit()
                    log_event(
                        "METADATA_MATCH_REJECTED",
                        media_id=media_id,
                        title=parsed.clean_title,
                        candidate_title=best_cand.title if best_cand else None,
                        confidence=confidence,
                        match_status=status_str,
                    )
                    return True

                # Fetch full canonical details for best candidate
                selected_provider = self.anilist_provider if best_cand.provider == "anilist" else self.provider
                details = await selected_provider.get_details(
                    provider_id=best_cand.provider_id,
                    media_type=best_cand.media_type,
                )
                if not details:
                    m.metadata_status = MetadataStatus.RETRYING
                    await session.commit()
                    return False

                # Deterministic Taxonomy Classification using canonical provider evidence
                taxonomy, cat = classify_media(parsed, details, raw_filename=m.filename, mime_type=m.mime_type)
                entity = await self.get_or_create_metadata_entity(details, taxonomy, session)

                # Search results sometimes include artwork that the details endpoint omits.
                # Keep that provider-returned artwork as a fallback instead of declaring the
                # item matched while silently discarding its available poster.
                if not entity.poster_path and best_cand.poster_path:
                    entity.poster_path = best_cand.poster_path
                if not entity.backdrop_path and best_cand.backdrop_path:
                    entity.backdrop_path = best_cand.backdrop_path

                m.metadata_entity_id = entity.id
                m.metadata_confidence = confidence
                m.metadata_status = (
                    MetadataStatus.MATCHED
                    if status_str == "MATCHED"
                    else MetadataStatus.LOW_CONFIDENCE
                )
                m.category = cat
                m.media_type = taxonomy.value


                m.series_key = self.get_series_key(m.filename, entity)
                # Set backwards-compatible poster and backdrop urls
                if not m.poster_override:
                    # Refresh stale/empty cached URLs on reprocessing; never overwrite manual overrides.
                    if details.poster_path:
                        m.poster_url = details.full_poster_url()
                    elif entity.poster_path:
                        if entity.poster_path.startswith(("http://", "https://")):
                            m.poster_url = entity.poster_path
                        elif entity.poster_path.startswith(("/t/p/", "t/p/")):
                            m.poster_url = f"https://image.tmdb.org/{entity.poster_path.lstrip('/')}"
                        else:
                            m.poster_url = f"https://image.tmdb.org/t/p/w500/{entity.poster_path.lstrip('/')}"
                    elif best_cand.poster_path:
                        if best_cand.poster_path.startswith(("http://", "https://")):
                            m.poster_url = best_cand.poster_path
                        elif best_cand.poster_path.startswith(("/t/p/", "t/p/")):
                            m.poster_url = f"https://image.tmdb.org/{best_cand.poster_path.lstrip('/')}"
                        else:
                            m.poster_url = f"https://image.tmdb.org/t/p/w500/{best_cand.poster_path.lstrip('/')}"

                if details.backdrop_path:
                    meta = json.loads(m.metadata_json or "{}")
                    meta["backdrop_url"] = details.full_backdrop_url()
                    m.metadata_json = json.dumps(meta)

                await session.commit()
                log_event(
                    "METADATA_MATCHED",
                    media_id=media_id,
                    canonical_title=details.title,
                    status=m.metadata_status.value,
                    taxonomy=taxonomy.value,
                    category=m.category,
                    confidence=confidence,
                )

                # Automatically cascade canonical metadata and identity to all prefix sibling episodes
                try:
                    await self.propagate_metadata_to_siblings(media_id, session=session)
                except Exception as ex:
                    logger.warning(f"Sibling propagation failed for #{media_id}: {ex}")

                asyncio.create_task(self._trigger_snapshot_export())

                return True

        except Exception as e:
            logger.error(f"Error enriching media #{media_id}: {e}", exc_info=True)
            async with AsyncSessionLocal() as session:
                m = await session.get(Media, media_id)
                if m and not m.metadata_locked:
                    m.metadata_status = MetadataStatus.FAILED
                    await session.commit()
            raise

    async def search_candidates_for_media(
        self, media_id: int, custom_query: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Search candidates for manual correction dialog in UI."""
        async with AsyncSessionLocal() as session:
            media = await session.get(Media, media_id)
            if not media:
                return []
            filename = media.filename

        parsed = parse_filename(filename)
        query = custom_query.strip() if custom_query and custom_query.strip() else parsed.clean_title

        candidates = await self.provider.search(
            query=query,
            year=parsed.year if not custom_query else None,
            media_type=parsed.media_type,
        )

        results = []
        for c in candidates:
            conf = calculate_match_confidence(parsed, c)
            results.append({
                "provider": c.provider,
                "provider_id": c.provider_id,
                "title": c.title,
                "original_title": c.original_title,
                "media_type": c.media_type,
                "release_year": c.release_year,
                "release_date": c.release_date,
                "overview": c.overview,
                "poster_url": (
                    c.poster_path if c.poster_path and c.poster_path.startswith(("http://", "https://"))
                    else f"https://image.tmdb.org/t/p/w342{c.poster_path}" if c.poster_path else None
                ),
                "backdrop_url": (
                    c.backdrop_path if c.backdrop_path and c.backdrop_path.startswith(("http://", "https://"))
                    else f"https://image.tmdb.org/t/p/w780{c.backdrop_path}" if c.backdrop_path else None
                ),
                "rating": c.rating,
                "confidence": conf,
            })
        results.sort(key=lambda x: x["confidence"], reverse=True)
        return results

    @staticmethod
    def get_title_prefix(title_or_filename: str, n_words: int = 3) -> str:
        """Extract normalized first N words, stripping noise, tags, and handles."""
        cleaned = re.sub(r"\.(mkv|mp4|avi|mov|m4v|webm|ts|flv)$", "", title_or_filename, flags=re.I)
        cleaned = re.sub(r"@[A-Za-z0-9_]+", " ", cleaned)
        cleaned = re.sub(r"\[[^\]]*\]|\([^)]*\)|\{[^}]*\}", " ", cleaned)
        cleaned = re.sub(
            r"^\s*(?:s\s*\d{1,2}\s*[-_]?\s*(?:e\s*\d{1,4}|ep\s*\d{1,4}|\d{1,4})|ep\s*\d{1,4}|episode\s*\d{1,4})\s*[-_:]*\s*",
            "",
            cleaned,
            flags=re.I,
        )
        cleaned = re.sub(
            r"\b(?:s\s*0*\d{1,2}\s*[._ -]*e\s*0*\d{1,4}|season\s*\d+|episode\s*\d+|ep\s*\d+|e\d+)\b.*$",
            "",
            cleaned,
            flags=re.I,
        )
        cleaned = re.sub(r"[^\w\s]", " ", cleaned)
        words = [w for w in cleaned.lower().split() if w]
        if not words:
            return ""
        return " ".join(words[:n_words])

    @staticmethod
    def titles_match_as_siblings(title_a: str, title_b: str) -> bool:
        """Determines if two titles or filenames belong to the same show/anime."""
        if not title_a or not title_b:
            return False

        pref_a = MetadataService.get_title_prefix(title_a, n_words=3)
        pref_b = MetadataService.get_title_prefix(title_b, n_words=3)
        if not pref_a or not pref_b:
            return False

        if pref_a == pref_b:
            return True

        strip_art = lambda p: re.sub(r"^(?:the|a|an)\s+", "", p).strip()
        core_a = strip_art(pref_a)
        core_b = strip_art(pref_b)
        clean_core_a = re.sub(r"([a-z])\1{2,}", r"\1\1", core_a)
        clean_core_b = re.sub(r"([a-z])\1{2,}", r"\1\1", core_b)
        if clean_core_a and clean_core_b and (clean_core_a == clean_core_b or clean_core_a.startswith(clean_core_b) or clean_core_b.startswith(clean_core_a)):
            if len(clean_core_a.split()) >= 2 or len(clean_core_b.split()) >= 2 or min(len(clean_core_a), len(clean_core_b)) >= 7:
                return True

        from difflib import SequenceMatcher
        if clean_core_a and clean_core_b and len(clean_core_a) >= 5 and len(clean_core_b) >= 5:
            if SequenceMatcher(None, clean_core_a, clean_core_b).ratio() >= 0.88:
                return True

        norm_a = re.sub(r"[^\w]", "", strip_art(title_a).lower())
        norm_b = re.sub(r"[^\w]", "", strip_art(title_b).lower())
        if norm_a and norm_b and (norm_a.startswith(norm_b) or norm_b.startswith(norm_a)):
            if min(len(norm_a), len(norm_b)) >= 8:
                return True

        return False

    def get_series_key(self, filename: str, entity: Optional[MetadataEntity] = None) -> str:
        """Deterministic normalized series key from canonical entity or clean title."""
        if entity and getattr(entity, "provider_id", None):
            return f"canonical_{entity.provider}_{entity.provider_id}"
        parsed = parse_filename(filename)
        clean = parsed.clean_title.casefold()
        clean = re.sub(r"^(?:the|a|an)\s+", "", clean)
        return re.sub(r"[^\w]", "", clean)

    async def propagate_metadata_to_siblings(
        self,
        media_id: int,
        session: Optional[AsyncSession] = None,
        status: MetadataStatus = MetadataStatus.MATCHED,
        lock: bool = False,
    ) -> int:
        """Cascades canonical metadata, title, category, and poster to all sister episodes."""
        own_session = session is None
        sess = session or AsyncSessionLocal()
        updated_count = 0
        try:
            target = await sess.get(Media, media_id)
            if not target or not target.metadata_entity_id:
                return 0

            entity = await sess.get(MetadataEntity, target.metadata_entity_id)
            if not entity:
                return 0

            target_series_key = f"canonical_{entity.provider}_{entity.provider_id}"
            target.series_key = target_series_key

            stmt = select(Media).where(Media.id != media_id)
            res = await sess.execute(stmt)
            all_other = res.scalars().all()

            for sib in all_other:
                # Do not override an explicitly user-locked entity if it already points elsewhere
                if sib.metadata_locked and sib.metadata_entity_id != entity.id and not lock:
                    continue

                # Do not allow a shorter or less specific title to overwrite an already established
                # longer/richer canonical entity unless forced/locked.
                if sib.metadata_entity_id and sib.metadata_entity_id != entity.id and not lock:
                    sib_ent = await sess.get(MetadataEntity, sib.metadata_entity_id)
                    if sib_ent and sib_ent.title:
                        if len(sib_ent.title.split()) > len(entity.title.split()):
                            continue

                is_sibling = False
                if sib.series_key == target_series_key:
                    is_sibling = True
                elif sib.metadata_entity_id == entity.id:
                    is_sibling = True
                elif self.titles_match_as_siblings(entity.title, sib.filename):
                    is_sibling = True
                elif self.titles_match_as_siblings(target.filename, sib.filename):
                    is_sibling = True
                else:
                    sib_clean = parse_filename(sib.filename).clean_title
                    target_clean = parse_filename(target.filename).clean_title
                    if self.titles_match_as_siblings(entity.title, sib_clean) or self.titles_match_as_siblings(
                        target_clean, sib_clean
                    ):
                        is_sibling = True

                if is_sibling:
                    sib.metadata_entity_id = entity.id
                    sib.metadata_status = status
                    if lock:
                        sib.metadata_locked = True
                    sib.metadata_confidence = max(sib.metadata_confidence or 0.0, 0.99)
                    sib.series_key = target_series_key
                    if not sib.poster_override and target.poster_url:
                        sib.poster_url = target.poster_url
                    if not sib.backdrop_override and target.metadata_json:
                        sib.metadata_json = target.metadata_json
                    if target.category:
                        sib.category = target.category
                    elif entity.category:
                        sib.category = entity.category
                    if target.media_type:
                        sib.media_type = target.media_type
                    updated_count += 1

                    # Cancel any pending/processing jobs for this sibling so they do not overwrite this match
                    from sqlalchemy import update
                    await sess.execute(
                        update(MetadataJob)
                        .where(
                            MetadataJob.media_id == sib.id,
                            MetadataJob.status.in_([MetadataJobStatus.PENDING, MetadataJobStatus.PROCESSING]),
                        )
                        .values(status=MetadataJobStatus.COMPLETED)
                    )

                    log_event(
                        "METADATA_SIBLING_PROPAGATED",
                        source_media_id=media_id,
                        sibling_media_id=sib.id,
                        sibling_filename=sib.filename,
                        canonical_title=entity.title,
                    )

            await sess.commit()

            if updated_count > 0:
                try:
                    from app.services.drive_service import drive_service
                    if drive_service.is_configured():
                        asyncio.create_task(drive_service.organize_existing_drive_media())
                except Exception as dex:
                    logger.debug(f"Drive re-org on sibling propagation: {dex}")

            return updated_count
        finally:
            if own_session:
                await sess.close()

    async def manually_select_metadata(
        self, media_id: int, provider_id: str, media_type: str = "movie", apply_to_series: bool = True
    ) -> bool:
        """Manually link media to chosen entity, locking it against auto-enrichment.

        If apply_to_series is True and media is episodic, links all sibling episodes in the series.
        """
        details = await self.provider.get_details(provider_id=provider_id, media_type=media_type)
        if not details:
            return False

        async with AsyncSessionLocal() as session:
            media = await session.get(Media, media_id)
            if not media:
                return False

            parsed = parse_filename(media.filename)
            taxonomy, cat = classify_media(parsed, details, raw_filename=media.filename)
            entity = await self.get_or_create_metadata_entity(details, taxonomy, session)

            media.metadata_entity_id = entity.id
            media.metadata_status = MetadataStatus.MANUAL
            media.metadata_confidence = 1.0
            media.metadata_locked = True
            media.category = cat
            media.media_type = taxonomy.value
            media.series_key = f"canonical_{entity.provider}_{entity.provider_id}"

            if details.poster_path and not media.poster_override:
                media.poster_url = details.full_poster_url()
            if details.backdrop_path and not media.backdrop_override:
                meta = json.loads(media.metadata_json or "{}")
                meta["backdrop_url"] = details.full_backdrop_url()
                media.metadata_json = json.dumps(meta)

            await session.commit()

            asyncio.create_task(self._trigger_snapshot_export())
            # Apply one canonical match/artwork to every sibling episode.
            if apply_to_series:
                await self.propagate_metadata_to_siblings(
                    media_id, session=session, status=MetadataStatus.MANUAL, lock=True
                )
            log_event(
                "METADATA_MANUALLY_OVERRIDDEN",
                media_id=media_id,
                provider_id=provider_id,
                title=details.title,
                taxonomy=taxonomy.value,
            )
            return True

    async def manual_update_metadata(
        self,
        media_id: int,
        title: Optional[str] = None,
        year: Optional[int] = None,
        category: Optional[str] = None,
        overview: Optional[str] = None,
        poster_override: Optional[str] = None,
        backdrop_override: Optional[str] = None,
    ) -> bool:
        """Allow explicit user edits for titles, categories, posters, and overviews."""
        async with AsyncSessionLocal() as session:
            media = await session.get(Media, media_id)
            if not media:
                return False

            media.metadata_locked = True
            media.metadata_status = MetadataStatus.MANUAL

            if category:
                media.category = category
            if poster_override is not None:
                media.poster_override = poster_override.strip() if poster_override.strip() else None
            if backdrop_override is not None:
                media.backdrop_override = backdrop_override.strip() if backdrop_override.strip() else None

            # If user modified canonical entity fields (title, year, overview)
            if title or year or overview:
                if media.metadata_entity_id:
                    entity = await session.get(MetadataEntity, media.metadata_entity_id)
                    if entity:
                        if title:
                            entity.title = title.strip()
                        if year:
                            entity.release_year = year
                        if overview:
                            entity.overview = overview.strip()
                else:
                    # Create custom local entity
                    new_entity = MetadataEntity(
                        provider="custom",
                        provider_id=f"custom_{media.id}",
                        media_type="movie",
                        category=media.category or "Movies",
                        title=title.strip() if title else media.filename,
                        release_year=year,
                        overview=overview.strip() if overview else None,
                    )
                    session.add(new_entity)
                    await session.flush()
                    media.metadata_entity_id = new_entity.id

            await session.commit()
            asyncio.create_task(self._trigger_snapshot_export())
            log_event("METADATA_MANUALLY_PATCHED", media_id=media_id)
            return True

    async def set_poster_override(self, media_id: int, poster_url: Optional[str], apply_to_series: bool = True) -> bool:
        """Set or clear manual poster override (propagates to series siblings if episodic)."""
        async with AsyncSessionLocal() as session:
            media = await session.get(Media, media_id)
            if not media:
                return False

            val = poster_url.strip() if (poster_url and poster_url.strip()) else None
            media.poster_override = val
            media.metadata_locked = True
            media.metadata_status = MetadataStatus.MANUAL

            if apply_to_series and media.media_type in (
                MediaTaxonomy.TV_SERIES.value,
                MediaTaxonomy.TV_EPISODE.value,
                MediaTaxonomy.ANIME_SERIES.value,
                MediaTaxonomy.ANIME_EPISODE.value,
            ):
                selected_key = self.get_series_key(media.filename)
                if selected_key:
                    sibling_stmt = select(Media).where(Media.id != media_id)
                    sibling_result = await session.execute(sibling_stmt)
                    for sibling in sibling_result.scalars().all():
                        is_same = (media.metadata_entity_id and sibling.metadata_entity_id == media.metadata_entity_id) or (
                            self.get_series_key(sibling.filename) == selected_key
                        )
                        if is_same:
                            sibling.poster_override = val
                            sibling.metadata_locked = True
                            sibling.metadata_status = MetadataStatus.MANUAL

            await session.commit()
            asyncio.create_task(self._trigger_snapshot_export())
            log_event("POSTER_OVERRIDE_UPDATED", media_id=media_id, poster_url=media.poster_override)
            return True

    async def set_backdrop_override(self, media_id: int, backdrop_url: Optional[str]) -> bool:
        """Set or clear manual backdrop override."""
        async with AsyncSessionLocal() as session:
            media = await session.get(Media, media_id)
            if not media:
                return False
            media.backdrop_override = backdrop_url.strip() if (backdrop_url and backdrop_url.strip()) else None
            media.metadata_locked = True
            media.metadata_status = MetadataStatus.MANUAL
            await session.commit()
            log_event("BACKDROP_OVERRIDE_UPDATED", media_id=media_id, backdrop_url=media.backdrop_override)
            return True

    async def unlock_metadata(self, media_id: int) -> bool:
        """Unlock media item and immediately return it to the automatic enrichment pipeline."""
        async with AsyncSessionLocal() as session:
            media = await session.get(Media, media_id)
            if not media:
                return False
            media.metadata_locked = False
            media.metadata_status = MetadataStatus.PENDING
            await session.commit()

        await self.enqueue_media_for_enrichment(media_id)
        log_event("METADATA_UNLOCKED", media_id=media_id)
        return True

    async def reprocess_media(self, media_id: int, force: bool = False) -> bool:
        """Enqueue single media item for metadata reprocessing."""
        async with AsyncSessionLocal() as session:
            media = await session.get(Media, media_id)
            if not media:
                return False
            if media.metadata_locked and not force:
                return False
            media.metadata_status = MetadataStatus.PENDING
            await session.commit()

        await self.enqueue_media_for_enrichment(media_id)
        return True

    async def backfill_library(
        self, force: bool = False, dry_run: bool = False, preserve_manual: bool = True
    ) -> Dict[str, Any]:
        """Audit and remediate metadata for library media items safely.

        If dry_run is True, classifies records and returns health counts without modifying DB.
        If dry_run is False, enqueues eligible items while strictly preserving manual locks.
        """
        async with AsyncSessionLocal() as session:
            # Fetch current active job media IDs to avoid duplicates
            active_jobs_stmt = select(MetadataJob.media_id).where(
                MetadataJob.status.in_([MetadataJobStatus.PENDING, MetadataJobStatus.PROCESSING])
            )
            active_res = await session.execute(active_jobs_stmt)
            active_job_media_ids = {row[0] for row in active_res.all()}

            stmt = select(
                Media.id, Media.metadata_status, Media.metadata_locked,
                Media.filename, Media.mime_type, Media.metadata_entity_id,
                Media.poster_url, Media.poster_override
            )
            res = await session.execute(stmt)
            rows = res.all()

            correct_with_poster = 0
            correct_missing_poster = 0
            unresolved = 0
            low_confidence = 0
            manually_locked = 0
            non_media = 0
            enqueued = 0

            for row in rows:
                mid, status, locked, fn, mime, entity_id, p_url, p_override = (
                    row[0], row[1], row[2], row[3], row[4], row[5], row[6], row[7]
                )
                if not is_media_file(fn, mime):
                    non_media += 1
                    continue
                if locked:
                    manually_locked += 1
                    if preserve_manual and not force:
                        continue

                has_poster = bool(p_override or p_url)
                if entity_id:
                    ent = await session.get(MetadataEntity, entity_id)
                    if ent and ent.poster_path:
                        has_poster = True

                if status in (MetadataStatus.MATCHED, MetadataStatus.MANUAL):
                    if has_poster:
                        correct_with_poster += 1
                    else:
                        correct_missing_poster += 1
                elif status == MetadataStatus.LOW_CONFIDENCE:
                    low_confidence += 1
                else:
                    unresolved += 1

                if dry_run:
                    continue

                if mid in active_job_media_ids:
                    continue

                needs_enrichment = False
                if force:
                    needs_enrichment = True
                elif status not in (MetadataStatus.MATCHED, MetadataStatus.MANUAL):
                    needs_enrichment = True
                elif not has_poster:
                    needs_enrichment = True

                if needs_enrichment:
                    m = await session.get(Media, mid)
                    if m and (not m.metadata_locked or force or not preserve_manual):
                        if force and m.metadata_locked:
                            m.metadata_locked = False
                        m.metadata_status = MetadataStatus.PENDING
                        job = MetadataJob(
                            media_id=mid,
                            status=MetadataJobStatus.PENDING,
                            attempt_count=0,
                            scheduled_at=utc_now(),
                        )
                        session.add(job)
                        active_job_media_ids.add(mid)
                        enqueued += 1

            if not dry_run:
                await session.commit()

        report = {
            "total_media": len(rows),
            "correct_with_poster": correct_with_poster,
            "correct_missing_poster": correct_missing_poster,
            "unresolved": unresolved,
            "low_confidence": low_confidence,
            "manually_locked": manually_locked,
            "skipped_locked": manually_locked,
            "skipped_complete": correct_with_poster,
            "non_media": non_media,
            "enqueued": enqueued,
            "dry_run": dry_run,
        }
        log_event("METADATA_BACKFILL_AUDIT", **report)
        return report


    async def get_metadata_stats(self) -> Dict[str, Any]:
        """Aggregate metadata library health metrics."""
        async with AsyncSessionLocal() as session:
            total = (await session.execute(select(func.count(Media.id)))).scalar() or 0
            stmt = select(Media.metadata_status, func.count(Media.id)).group_by(Media.metadata_status)
            res = await session.execute(stmt)
            counts = {str(k.value if hasattr(k, "value") else k): v for k, v in res.all()}

            matched = counts.get(MetadataStatus.MATCHED.value, 0)
            manual = counts.get(MetadataStatus.MANUAL.value, 0)
            low_conf = counts.get(MetadataStatus.LOW_CONFIDENCE.value, 0)
            not_found = counts.get(MetadataStatus.NOT_FOUND.value, 0)
            failed = counts.get(MetadataStatus.FAILED.value, 0)
            pending = counts.get(MetadataStatus.PENDING.value, 0)
            processing = counts.get(MetadataStatus.PROCESSING.value, 0)
            retrying = counts.get(MetadataStatus.RETRYING.value, 0)

            resolved = matched + manual
            match_pct = round((resolved / total * 100), 1) if total > 0 else 0.0

            return {
                "total_media": total,
                "matched": matched,
                "manual": manual,
                "low_confidence": low_conf,
                "not_found": not_found,
                "failed": failed,
                "pending": pending,
                "processing": processing,
                "retrying": retrying,
                "match_percentage": match_pct,
            }

    async def get_metadata_diagnostics(self, media_id: int) -> Dict[str, Any]:
        """Section 44: Comprehensive diagnostic view for inspecting how a media item was resolved."""
        async with AsyncSessionLocal() as session:
            media = await session.get(Media, media_id)
            if not media:
                return {"error": "Media item not found"}

            parsed = parse_filename(media.filename)
            entity = None
            if media.metadata_entity_id:
                entity = await session.get(MetadataEntity, media.metadata_entity_id)

            candidates = []
            if self.provider.is_configured():
                try:
                    raw_cands = await self.provider.search(
                        query=parsed.clean_title,
                        year=parsed.year,
                        media_type=parsed.media_type,
                    )
                    for c in raw_cands:
                        conf = calculate_match_confidence(parsed, c)
                        candidates.append({
                            "provider_id": c.provider_id,
                            "title": c.title,
                            "media_type": c.media_type,
                            "year": c.release_year,
                            "confidence": conf,
                            "popularity": c.popularity,
                        })
                except Exception as e:
                    candidates = [{"error": str(e)}]

            resolved_poster = get_media_poster_url(media, entity)
            resolved_backdrop = get_media_backdrop_url(media, entity)

            return {
                "media_id": media.id,
                "original_filename": media.filename,
                "mime_type": media.mime_type,
                "is_media_file": is_media_file(media.filename, media.mime_type),
                "parsed": {
                    "clean_title": parsed.clean_title,
                    "year": parsed.year,
                    "media_type": parsed.media_type,
                    "season": parsed.season,
                    "episode": parsed.episode,
                    "quality": parsed.quality,
                    "release_group": parsed.release_group,
                },
                "category": media.category,
                "media_type": media.media_type,
                "metadata_status": media.metadata_status.value if hasattr(media.metadata_status, "value") else str(media.metadata_status),
                "metadata_confidence": media.metadata_confidence,
                "metadata_locked": media.metadata_locked,
                "poster_override": media.poster_override,
                "backdrop_override": media.backdrop_override,
                "resolved_poster_url": resolved_poster,
                "resolved_backdrop_url": resolved_backdrop,
                "canonical_entity": {
                    "id": entity.id,
                    "provider": entity.provider,
                    "provider_id": entity.provider_id,
                    "title": entity.title,
                    "year": entity.release_year,
                    "media_type": entity.media_type,
                    "category": entity.category,
                    "rating": entity.rating,
                    "origin_country": entity.origin_country,
                    "original_language": entity.original_language,
                } if entity else None,
                "candidates_scored": candidates,
            }


metadata_service = MetadataService()
