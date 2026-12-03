from initialize import cookie_file, deno_bin, ytdlp_remote_components
import logging
import os
import shutil
import tempfile
import yt_dlp
import json
import random
import time
import requests
from utils import input_is
from download_errors import is_format_unavailable_error
from ytmusicapi import YTMusic
from typing import Tuple, List
from pathlib import Path
from functools import lru_cache


# PSA: strictly define all substring patterns to avoid conflicts
# the name of the module
name = 'youtube'

# what the tool can receive from the module
target = 'track'

# substring patterns to match in a URL
url_patterns = ['youtube.com', 'youtu.be', 'youtube.', ]

# substring to recognize a playlist object
playlist_identifier = '/playlist?'

# substring to recognize an album object
album_identifier = ' '  # YouTube does not have album object types

def playlist_handler(url: str) -> list:
    playlist_id = url.split('list=')[-1].split('&')[0]
    try:
        playlist = YTMusic().get_playlist(playlist_id, limit=None)
    except Exception:
        return []
    return [
        f'https://www.youtube.com/watch?v={t["videoId"]}'
        for t in playlist.get('tracks', [])
        if t.get('videoId')
    ]


@lru_cache(maxsize=32)
def _ytmusic_client(market: str) -> YTMusic:
    # Cache one client per market/location to reuse sessions/headers.
    return YTMusic(location=market)

def url_unshortner(object_url: str) -> str:
    return object_url


def sort_lookup(query: dict, matched_obj: dict | None) -> Tuple[str | None, dict | None]:
    track_uri = url2uri(query['track_url'])
    track_tags = matched_obj
    return track_uri, track_tags


def get_search_platform():
    from modules import spotify
    return spotify


def url2uri(url: str, raw=False) -> str:
    uri = url.split('&')[0].split('watch?v=')[-1].split('?si=')[0].split('.be/')[-1]
    domain = '' if raw else name
    uri = f'{domain}.{uri}'
    if len(uri) != 19:
        raise ValueError(f'Inappropriate URI length "{uri}" constructed from "{url}".')
    return uri


def get_artist(item: dict) -> str:
    if 'artists' in item:
        return "; ".join([a['name'] for a in item['artists']])
    return ''


def item2desc(item: dict) -> Tuple[str]:
    title = item['title'] if 'title' in item else ''
    return title, get_artist(item)


def uri2url(uri: str) -> str:
    return f'https://www.youtube.com/watch?v={uri.split(".")[-1]}'


def _ytmusic_search_with_retry(
    ytmusic: YTMusic,
    *,
    query: str,
    filter: str | None,
    limit: int,
    logger: logging.Logger | None = None,
    max_attempts: int = 5,
    base_sleep: float = 0.5,
) -> list[dict]:
    """
    Retry wrapper around ytmusic.search to handle transient non-JSON/empty/blocked responses.
    """
    logger = logger or logging.getLogger(__name__)

    for attempt in range(1, max_attempts + 1):
        try:
            return ytmusic.search(query=query, filter=filter, limit=limit)

        except (json.JSONDecodeError, requests.RequestException) as e:
            # Usually: empty body, HTML consent page, 403/429, transient 5xx, etc.
            if attempt >= max_attempts:
                logger.warning(
                    "YTMusic search failed after %d attempts (filter=%s) for query=%r: %s",
                    attempt, filter, query, e,
                )
                return []

            # exponential backoff with jitter
            sleep_s = base_sleep * (2 ** (attempt - 1)) + random.uniform(0, 0.25)
            logger.info(
                "YTMusic search transient failure (attempt %d/%d, filter=%s). "
                "Sleeping %.2fs then retrying. Error: %s",
                attempt, max_attempts, filter, sleep_s, e,
            )
            time.sleep(sleep_s)

        except KeyError:
            # Your existing known ytmusicapi parsing edge case
            return []

        except Exception as e:
            # Unknown: don’t crash the whole run; treat as no results
            logger.warning(
                "YTMusic search unexpected error (filter=%s) query=%r: %s",
                filter, query, e,
            )
            return []

    return []  # unreachable


def search_yt(query: str, market, limit=1, logger: logging.Logger | None = None) -> List[dict]:
    """
    This method prioritizes three search strategies:
    1. Top result of all videos
    2. Song videos
    3. Any videos
    """
    logger = logger or logging.getLogger(__name__)

    yt_search_results: list[dict] = []
    ytmusic = _ytmusic_client(market)

    for filter in (None, 'songs', 'videos'):
        results = _ytmusic_search_with_retry(
            ytmusic,
            query=query,
            filter=filter,
            limit=limit,
            logger=logger,
        )

        if any(results):
            if filter is None and 'Top result' in [r.get('category') for r in results]:
                yt_search_results.extend([r for r in results if r.get('category') == 'Top result'])
            else:
                yt_search_results.extend(results)

            if len(yt_search_results) >= limit:
                break

    return yt_search_results[:limit]


def _video_details(video_id: str, logger: logging.Logger | None = None) -> dict | None:
    """The `videoDetails` block of a video, or None when YouTube does not
    provide one (unavailable video) or the lookup itself fails."""
    logger = logger or logging.getLogger(__name__)
    try:
        song = YTMusic().get_song(video_id)
    except Exception as e:  # network hiccup, parsing change, ...
        logger.warning('YTMusic get_song failed for %s: %s', video_id, e)
        return None
    details = song.get('videoDetails') if isinstance(song, dict) else None
    if not details or not details.get('title'):
        return None
    return details


def get_description(track_url: str, query: str | None = None, **kwargs) -> dict | None:
    """
    Receives the link to a YouTube or YouTube Music video and returns the title

    Args:
        :param query: what to search YouTube for; defaults to the URL
        :param track_url: URL of the video as string

    Returns:
        :return: key information of the YouTube video as dict
        :rtype: dict or None
    """
    logger: logging.Logger = kwargs.get('logger') or logging.getLogger(__name__)
    ps = kwargs['print_space'] if 'print_space' in kwargs else 0
    market = kwargs['market']
    if query is None:
        track_url = track_url.split('&')[0]
        track_uri = url2uri(track_url).split('.')[-1] if query is None else query
        meta = _video_details(track_uri, logger)
        if meta is None:
            # Private / removed / region-blocked entry (common in editorial playlists).
            # Skip just this item: raising here used to abort the whole playlist
            # (KeyError: 'videoDetails'), and every retry crashed on the same video.
            logger.warning('%s Video "%s" is unavailable (private, removed or blocked); skipping.',
                           'ValueError:'.ljust(ps), track_url)
            return None
        raw_title, raw_author = meta['title'], meta['author']
        raw_duration = int(meta['lengthSeconds'])
        query = f'{raw_title} {raw_author}'
    else:
        raw_duration = None
    search_result = search_yt(query, market, limit=1)[0]

    # search_yt() "refines" the raw video into a canonical YouTube Music
    # entry by fuzzy title/artist match alone -- it can land on a wildly
    # different, unrelated song (e.g. a 19s raw clip "refined" into an
    # unrelated multi-minute track sharing the same title text). If the
    # refined candidate's duration doesn't fit the raw video's own actual
    # length, don't trust it: fall back to the raw video's own
    # title/author/duration instead of silently matching on the substitute.
    if search_result is not None and raw_duration:
        candidate_duration = search_result.get('duration_seconds')
        tolerance = kwargs.get('tolerance', 0.1)
        if candidate_duration and abs(candidate_duration / raw_duration - 1) > tolerance:
            logger.warning(
                '%s Ignoring %ss YouTube Music refinement for a %ss video '
                '(too different); using the video\'s own title/duration instead.',
                'ValueError:'.ljust(ps), candidate_duration, raw_duration)
            search_result = {
                'title': raw_title,
                'artists': [{'name': raw_author}],
                'duration_seconds': raw_duration,
            }

    if search_result is None:
        logger.warning('%s No video found for "%s"', 'ValueError:'.ljust(ps), track_url)

        # If default response is None we can request input from the user
        if kwargs['response'] is None:
            try_manual = input('How to continue?\n'
                               '1) Manual YouTube [Q]uery\n'
                               '2) Manual track [D]escription\n'
                               '3) [Abort]\n')
        else:
            try_manual = False

        # Act according to answer on how to continue
        # Accept both the letter/word shortcuts (input_is) and the numbers
        # actually shown in the prompt above ("1)", "2)", "3)").
        if not try_manual or try_manual == '3' or input_is('Abort', try_manual):
            return None
        elif try_manual == '1' or input_is('Query', try_manual):
            new_yt_query = input('Give YouTube Query:  ')
            return get_description(track_url, new_yt_query, **kwargs)
        elif try_manual == '2' or input_is('Description', try_manual):
            search_result = {
                'title': input('Video title?  '),
                'duration_seconds': input('Video duration in seconds?  '),
                'artists': [{'name': input('Artist name?  ')}],
                'album': {'name': input('Album name?  ')},
            }
        else:
            # Any unrecognized response falls through here rather than
            # continuing on with search_result still None, which would
            # otherwise crash trying to unpack it below.
            logger.warning('%s Unrecognized response "%s", aborting.',
                           'ValueError:'.ljust(ps), try_manual)
            return None

    # Safely get all parameters
    artist = get_artist(search_result)
    album = search_result['album']['name'] if 'album' in search_result else None
    if 'duration_seconds' in search_result:
        duration = search_result['duration_seconds']
    else:
        duration = int(YTMusic().get_song(track_uri)['videoDetails']['lengthSeconds'])
    # We return a series object that we can use for matching
    description = {'track_url': track_url,
                   'title': search_result['title'],
                   'artist': artist,
                   'album': album,
                   'duration': duration}
    return description


def audio_download(youtube_url: str, audio_fname: str | Path, quality:int, logger: logging.Logger | None = None) -> None:
    # ydl does not need the extension
    logger = logger or logging.getLogger(__name__)

    # TODO: can paths have periods?
    fname, codec = str(audio_fname).split(os.extsep)

    # Configure download settings
    ydl_opts = {
        'format': 'bestaudio/best',
        'postprocessors': [{
            'key': 'FFmpegExtractAudio',
            'preferredcodec': codec,
            'preferredquality': quality,
        }],
        'outtmpl': fname,
        "ffmpeg_location": "/usr/bin/ffmpeg",
    }

    # --- EJS / JS challenge solving (YouTube) ---
    # Use deno if configured/found; this is the equivalent of:
    #   --js-runtimes "deno:/path/to/deno" --remote-components ejs:github
    if deno_bin and os.path.isfile(deno_bin):
        ydl_opts["js_runtimes"] = {
            "deno": {"path": deno_bin}
        }

        # remote_components: use a list to avoid parsing differences
        if ytdlp_remote_components:
            # allow both "ejs:github" and "ejs:github,ejs:npm" from env
            comps = [c.strip() for c in str(ytdlp_remote_components).split(",") if c.strip()]
            ydl_opts["remote_components"] = comps
    else:
        logger.warning("DENO_BIN not configured/found; YouTube signature solving may fail")
    
    ydl_opts['logger'] = logger

    # yt-dlp rewrites its cookiefile on close with whatever the server last
    # sent back. Pointed at the user's export that is destructive twice over:
    # a signed-out response silently overwrites the login cookies, and the
    # DAEMONs run several downloads at once against the same path. Hand each
    # run a throwaway copy so the export stays exactly as it was exported.
    scratch_cookies = None
    if cookie_file:
        if os.path.isfile(cookie_file):
            logger.info('Cookie file found: %s', cookie_file)
            fd, scratch_cookies = tempfile.mkstemp(prefix='web2mp3-cookies-', suffix='.txt')
            os.close(fd)
            shutil.copyfile(cookie_file, scratch_cookies)
            ydl_opts.update({'cookiefile': scratch_cookies})
        else:
            logger.warning('Provided cookiefile does not exist. Ignored.')
    # Attempt download
    try:
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([youtube_url])
        except yt_dlp.utils.DownloadError as e:
            # The "SABR-only streaming experiment" (yt-dlp #12482) is applied
            # per logged-in account. The warning alone is harmless (yt-dlp
            # falls back to its other clients), but if it leaves no usable
            # audio format, an anonymous session is not subject to it.
            if not (scratch_cookies and is_format_unavailable_error(e)):
                raise
            logger.warning('No usable audio format with cookies (%s); '
                           'retrying once without cookies.', e)
            anon_opts = {k: v for k, v in ydl_opts.items() if k != 'cookiefile'}
            with yt_dlp.YoutubeDL(anon_opts) as ydl:
                ydl.download([youtube_url])
        logger.info('YouTube download successful')
    except BaseException as e:
        logger.error('YouTube download failed: %s', e)
        if not cookie_file:
            logger.warning('Warning: No COOKIE_FILE was found. Without COOKIE_FILE '
                   'file restricted download will fail.')
        raise
    finally:
        if scratch_cookies:
            try:
                os.unlink(scratch_cookies)
            except OSError:
                pass


def search(search_query, **kwargs) -> List[dict]:
    return search_yt(
        query=search_query,
        market=kwargs['market'],
        limit=kwargs['search_limit'],
        logger=kwargs.get("logger"),
    )


def t_extractor(*items, query_duration=1) -> List[float | None]:
    # Returns duration of a track from a list of tracks as float
    res = [i['duration_seconds'] if 'duration_seconds' in i else None for i in items]
    res = [i / query_duration if i is not None else None for i in res]
    return res


def validate_items(items: List[dict]) -> List[int]:
    """
    Validates the presence and population of 'title' and 'videoId' fields
    in a list of dictionaries.

    :param items: A list of dictionaries to validate.
    :return: A list of indices (1-based) for dictionaries that have both
             'title' and 'videoId' populated.
    :rtype: List[int]
    """
    valid_digits = []
    for n, i in enumerate(items, 1):
        if 'title' in i and 'videoId' in i and i['videoId'] is not None:
            valid_digits.append(n)
    return valid_digits


def get_meta_info(item: dict) -> dict:
    return {
        'track_uri': 'youtube.' + item['videoId'],
        'title': item['title'],
        'artist': item['artists'][0]['name'],
        'artists': get_artist(item),
        'duration': item['duration_seconds'],
    }


def manual_handler(print_space=24, **kwargs) -> str:
    url =  input('>>> Provide YouTube URL: '.ljust(print_space)).split('&')[0]
    return {'track_uri': url2uri(url)}

