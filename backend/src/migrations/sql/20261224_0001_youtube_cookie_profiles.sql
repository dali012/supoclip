-- YouTube accounts yt-dlp may download with when YouTube refuses an anonymous request
-- (src/youtube_cookies.py, docs/youtube-download.md).
--
-- cookies_encrypted: a Netscape cookie file, encrypted like app_settings. YouTube renews an
-- account's cookies as they are used; revision keeps two jobs from saving over each other.
-- Undo: DROP TABLE IF EXISTS youtube_cookie_profiles;
CREATE TABLE IF NOT EXISTS youtube_cookie_profiles (
    name VARCHAR(40) PRIMARY KEY,
    position INTEGER NOT NULL DEFAULT 0,
    cookies_encrypted TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    signed_out BOOLEAN NOT NULL DEFAULT false,
    retry_after TIMESTAMP WITH TIME ZONE,
    last_error VARCHAR(500),
    last_used_at TIMESTAMP WITH TIME ZONE,
    refreshed_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);
