FROM python:3.14.10-slim-bookworm@sha256:516b51cb9db2ef061e465c803e50f64361b82cefd91e525b889b967b83e83527 AS base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY deploy/debian.sources /etc/apt/sources.list.d/debian.sources
# Installing FFmpeg alone leaves preinstalled base libraries at older versions.
# Apply updates from the same signed, immutable snapshot before adding FFmpeg.
RUN apt-get update && apt-get upgrade -y --no-install-recommends && \
    apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core && \
    rm -rf /var/lib/apt/lists/*
COPY requirements.txt requirements.lock ./
RUN python -m pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements.lock && python -m pip check
RUN groupadd --gid 10001 secretary && \
    useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin secretary && \
    mkdir -p /app/data && chown 10001:10001 /app/data
COPY ai.py config.py main.py media_archive.py storage.py ui.py runtime_config.py runtime_health.py business_runtime.py summary_runtime.py summary_synthesis.py change_notifications.py analysis_notifications.py audio_validation.py voice_pipeline.py voice_runtime.py ./
COPY owner_tasks.py owner_attempts.py owner_context.py owner_context_commands.py owner_api.py owner_commands.py owner_menu.py ./
COPY owner_drafts.py owner_message_templates.py ./
COPY dialog_memory.py dialog_commands.py dialog_request.py text_archive.py xai_runtime.py ./
COPY secretary_control.py memory_budget.py ./
COPY claude_budget.py claude_provider.py provider_clients.py public_web_search.py ./
COPY owner_chat_exports.py owner_export_collector.py owner_export_delivery.py owner_export_service.py ./
COPY owner_contact_sync.py ./
COPY addressbook_review.py ./
COPY owner_assistant_chat.py ./
COPY speech_output.py speech_budget.py ./
COPY google_client.py google_state.py google_service.py google_runtime.py google_menu.py ./
COPY calendar_intent.py calendar_business.py owner_calendar_voice.py ./
COPY mail_summary.py miniapp_auth.py miniapp_state.py miniapp_service.py miniapp_server.py ./
COPY owner_journal.py miniapp_voice.py ./
COPY owner_workspace.py storage_dashboard.py privacy_vault.py private_reply_policy.py ./
COPY contact_directory.py owner_contacts.py ./
COPY report_documents.py archive_history.py video_note_audio.py miniapp_archive.py ./
COPY personalization.py personalization_runtime.py personalization_service.py archive_profiles.py ./
COPY reply_style.py style_adaptation.py export_speech.py ./
COPY historical_style.py ./
COPY historical_traits.py ./
COPY business_speech.py business_speech_store.py speech_telegram.py ./
COPY reply_safety.py file_request_review.py public_file_format.py source_context.py ./
COPY short_memory.py person_memory.py ./
COPY video_decode_limits.py video_decoder_worker.py ./
COPY image_pipeline.py image_runtime.py usage_meter.py ./
COPY document_intake.py document_reader.py document_runtime.py file_catalog.py file_service.py ./
COPY video_frames.py video_understanding.py ./
COPY abuse_limits.py mp4_preparation.py ./
COPY google_files.py cloud_file_service.py ./
COPY public_file_source.py public_file_service.py ./
COPY public_file_runtime.py catalog_file_runtime.py file_send_policy.py ./
COPY file_delivery.py official_documents.py official_document_runtime.py ./
COPY academic_knowledge.py academic_conversation.py ./
COPY academic_collection.py academic_collector.py academic_retrieval.py academic_integration.py academic_service.py ./
COPY academic_category.py owner_academic.py ./
COPY student_scope.py study_library.py study_library_runtime.py study_drive_client.py study_guide.py ./
COPY group_schedule_source.py group_schedule_install.py group_timetable.py ./
COPY teacher_cases.py teacher_correspondence.py teacher_runtime.py teacher_directory.py teacher_gmail.py teacher_index.py teacher_sent.py ./
COPY miniapp/index.html miniapp/style.css miniapp/app.mjs miniapp/api.mjs ./miniapp/
COPY miniapp/voice.mjs ./miniapp/
COPY miniapp/personalization.mjs miniapp/timing.mjs ./miniapp/
COPY miniapp/contacts.mjs ./miniapp/
COPY miniapp/academic.mjs ./miniapp/
COPY miniapp/exports.mjs ./miniapp/
COPY miniapp/assistant.mjs ./miniapp/
COPY miniapp/speech.mjs ./miniapp/
COPY scripts/provision_owner.py ./scripts/provision_owner.py
COPY scripts/backup.py scripts/prepare_rollback.py ./scripts/
USER 10001:10001

FROM base AS test
COPY academic_evaluation.py ./
COPY requirements-collector.txt requirements-collector-build.lock ./
COPY compose.staging.yml Dockerfile .dockerignore .gitignore ./
COPY scripts/check.py scripts/container_smoke.py scripts/check_container.py ./scripts/
COPY scripts/lock_dependencies.py scripts/check_https.py scripts/scan_image.py scripts/install_grype.py scripts/ci_log_summary.py ./scripts/
COPY scripts/publish_image.py ./scripts/
COPY scripts/build_study_library.py scripts/import_published_ikm.py ./scripts/
COPY .github/workflows/checks.yml ./.github/workflows/checks.yml
COPY .gitleaks.toml ./
COPY scripts/prepare_https_bridge.py ./scripts/
COPY deploy/ ./deploy/
COPY tests/ ./tests/
CMD ["python", "scripts/check.py", "--tests-only"]

FROM base AS collector
USER 0:0
COPY requirements-collector.txt requirements-collector-build.lock /opt/collector-locks/
RUN python -m pip install --no-cache-dir --require-hashes --only-binary=:all: -r /opt/collector-locks/requirements-collector-build.lock && \
    python -m pip install --no-cache-dir --require-hashes --no-build-isolation -r /opt/collector-locks/requirements-collector.txt && \
    python -m pip check
USER 10001:10001
HEALTHCHECK NONE
CMD ["python", "academic_collector.py", "--config", "/run/collector/config.json", "--read-only"]

FROM base AS runtime
ENV SECRETARY_ENV=staging \
    SECRETARY_HEALTH_FILE=/tmp/secretary-polling-health
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 CMD ["python", "runtime_health.py"]
CMD ["python", "main.py"]
