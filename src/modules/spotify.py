import initialize
from utils import _parse_retry_after_seconds
from tag_manager import get_track_tags, manual_track_tags
from spotipy.exceptions import SpotifyException
import requests
import logging
from typing import Tuple, List

# PSA: strictly define all substring patterns to avoid conflicts
# the name of the module
name = 'spotify'

# what the tool can receive from the module
target = 'tags'

# patterns to match in a URL
url_patterns = ['open.spotify.com', 'spotify.link', 'spotify.', ]

# substring to recognize a playlist object
playlist_identifier = '/playlist/'
album_identifier = '/album/'


def spotify_call_with_backoff(func, *args, logger: logging.Logger | None = None, **kwargs):
    """Call a spotipy function and fail hard on HTTP 429.

    Spotify's Retry-After on a quota-exhausted 429 is measured in hours
    (e.g. 76 000 s ≈ 21 h). Sleeping and retrying inside the same session
    would block the process for the rest of the day without any guarantee of
    recovery, so we raise immediately with a human-readable message instead.
    """
    try:
        return func(*args, **kwargs)
    except SpotifyException as e:
        if getattr(e, "http_status", None) != 429:
            raise
        headers = getattr(e, "headers", None) or getattr(e, "response_headers", None)
        retry_after = _parse_retry_after_seconds(headers)
        hint = (
            f" Retry-After={retry_after:.0f}s ({retry_after / 3600:.1f}h)."
            if retry_after is not None else ""
        )
        raise RuntimeError(
            f"Spotify daily quota exhausted (HTTP 429).{hint} Restart the app tomorrow."
        ) from e


def spotify_timeout_handler(func, *args, **kwargs):
    # Strip legacy call-site kwargs that no longer apply.
    kwargs.pop("max_time_outs", None)
    logger = kwargs.pop("_logger", None) or kwargs.pop("__logger", None)
    return spotify_call_with_backoff(func, *args, logger=logger, **kwargs)


def url_unshortner(object_url: str) -> str:
    if 'spotify.link' in object_url:
        # Don't allow this to block forever on a flaky network
        r = requests.head(object_url, allow_redirects=True, timeout=15)
        object_url = r.url
    return object_url


def general_handler(url: str, method) -> list:
    """
    Handles objects containing multiple tracks such as playlists and albums.
    Returns a list of track URLs
    :param url:     Object url
    :type url:      str
    :param method:  Method to call on the spotify_api
    :type method:   function
    :return:
    """
    uri = url2uri(url, raw=True)
    try:
        _response = spotify_timeout_handler(method, uri)
        results = _response['tracks'] if 'tracks' in _response else _response
    except RuntimeError as e:
        # Exhausted retries (likely heavy throttling)
        print(str(e))
        return []
    except SpotifyException as e:
        mtd = method.__name__.capitalize()
        if e.http_status == 404:
            print(f'{mtd}NotFound: The object you are looking for is probably '
                  f'private')
        else:
            print(f'Unknown Spotify Error in retrieving {mtd} items')
        return []
    object_items = results['items']
    while results['next']:
        # spotify_api.next may also be throttled (HTTP 429)
        try:
            results = spotify_timeout_handler(initialize.get_spotify_client().next, results)
        except RuntimeError as e:
            print(str(e))
            return []
        object_items.extend(results['items'])
    if 'track' in object_items[0]:
        object_items = [i['track'] for i in object_items]
    # TODO: Somehow, sometimes t is None when multiple URLs are provided?
    # The current line fixes it, but what happens? Potentially returns empty list for unknown reason.
    # object_urls = [uri2url(t['id']) for t in object_items]
    object_urls = [uri2url(t['id']) for t in object_items if t is not None and t['id'] is not None]

    # omit objects that did not have a URL, such as unavailable content
    object_urls = [u for u in object_urls if u is not None]
    return object_urls


def playlist_handler(url: str) -> list:
    return general_handler(url, initialize.get_spotify_client().playlist_items)


def album_handler(url: str) -> list:
    # Forwards the album method to the general_handle
    return general_handler(url, initialize.get_spotify_client().album)


def sort_lookup(query: dict, matched_obj: dict | None) -> Tuple[str | None, dict | None]:
    # Sorts the mp3 URL and track tags
    track_uri = None if matched_obj is None else matched_obj['track_uri']
    track_tags = query
    return track_uri, track_tags


def get_search_platform():
    # Returns the module that handles the search platform
    from modules import youtube
    return youtube


def item2desc(item: dict) -> Tuple[str]:
    item = get_track_tags(item, do_light=True)
    return item['title'], item['artist']


def get_description(track_url: str, **kwargs) -> dict | None:
    market = kwargs['market']
    # Gets information about the track that will be used as query for matching
    try:
        item = spotify_timeout_handler(
            initialize.get_spotify_client().track,
            track_url,
            market=market,
            max_time_outs=kwargs.get("max_time_outs", 10),
            _logger=kwargs.get("logger"),
        )
    except RuntimeError as e:
        # Retries exhausted (most commonly due to heavy throttling). Say so:
        # callers only see None and would otherwise report a vague failure.
        print(f'Spotify track lookup skipped (rate limited): {e}')
        return None
    except SpotifyException:
        # The track was not found
        return None

    if not item:
        return None

    # Be defensive: don't assume Spotify response is always populated.
    item['title'] = item.pop('name', None)
    return get_track_tags(item, logger=kwargs.get("logger"))


def url2uri(url: str, raw=False) -> str:
    uri = url.split('?')[0].split('/track/')[-1].split('/playlist/')[-1]
    domain = '' if raw else 'spotify.'
    return f'{domain}{uri}'


def uri2url(uri: str) -> str | None:
    return f"https://open.spotify.com/track/{uri.split('.')[-1]}"


def search(search_query, **kwargs) -> List[dict]:
    search_limit = kwargs['search_limit']
    market = kwargs['market']
    try:
        results = spotify_timeout_handler(
            initialize.get_spotify_client().search,
            q=search_query,
            limit=search_limit,
            market=market,
            type='track',
            max_time_outs=kwargs.get("max_time_outs", 10),
            _logger=kwargs.get("logger"),
        )
    except RuntimeError as e:
        # Throttled: the search never ran. Without this message the caller only
        # sees an empty list and reports "No results found", which is misleading.
        print(f'Spotify search skipped (rate limited, NOT "no results"): {e}')
        return []
    items = results['tracks']['items']

    # Rename track name to track title
    for item in items:
        item['title'] = item.pop('name')
    return items


def t_extractor(*items, query_duration=1) -> list:
    # Returns duration of a track from a list of tracks as float
    return [i['duration_ms'] / 1000 / query_duration for i in items]


def validate_items(items: List[dict]) -> List[int]:
    """
    Validates the presence and population of 'title' and 'videoId' fields
    in a list of dictionaries.

    AFAIK Spotify meta data is always complete

    :param items: A list of dictionaries to validate.
    :return: A list of indices (1-based) for dictionaries that have both
             'title' and 'videoId' populated.
    :rtype: List[int]
    """
    return list(range(1, len(items) + 1))

def get_meta_info(item: dict) -> dict:
    return get_track_tags(item)


def manual_handler(print_space=24, **kwargs) -> dict:
    logger: logging.Logger = kwargs.get('logger') or logging.getLogger(__name__)
    logger.info('Provide manual track info: ')
    return manual_track_tags(print_space=print_space, **kwargs)
