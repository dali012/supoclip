# Personal registry deployment: authorized media ingestion

The registry backend image applies a targeted yt-dlp 2026.11.23 overlay after the existing frozen dependency installation. The uv lockfile is unchanged: regenerate and verify it in a subsequent dependency maintenance change. The normal unit test environment still uses the original lockfile. The compatible EJS dependency is resolved by yt-dlp's default extra. The image build verifies the yt-dlp version.

Optional cookie authentication for direct downloads and direct metadata: mount the host directory /opt/supoclip/secrets read-only (or set YOUTUBE_SECRETS_DIR), set YOUTUBE_COOKIES_FILE=/run/supoclip-secrets/youtube-cookies.txt, and ensure the regular Netscape cookie file is readable by the container user and mode 0600. Never commit or log this credential. Each invocation gets its own disposable private copy. Proxy and external provider credential handling remains unchanged. Use only for authorized content and permitted access. No guarantee that authentication will succeed.

YOUTUBE_PREFERRED_CODEC=h264 opts into H.264 preference, without changing the existing height cap. Direct downloads retain partial files for retry, and TLS verification is enabled. Transfer logs report sampled numeric throughput. Existing source cache and provider order are preserved. No change to download concurrency, audio-first paths, or external provider configuration. Benchmark complete media transfers before claiming a speedup.

Run uv run pytest tests/unit/test_youtube_ingestion_options.py. Verify image build, then test an authorized source in the deployed worker. No frontend changes.
