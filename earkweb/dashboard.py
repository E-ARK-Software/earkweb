#!/usr/bin/env python
# coding=UTF-8
"""
Data sources for the repository dashboard.

Kept apart from the views so each figure can be tested on its own, and so a
failure of one panel (Solr being down, for instance) cannot take out the page.
"""

import json
import logging
import os
from datetime import datetime, timedelta

import pysolr
from django.db.models import Count, Q
from django.utils import timezone

from config.configuration import solr_core_url
from earkweb.models import InformationPackage

logger = logging.getLogger(__name__)

# Solr documents for content files live under representations/<id>/data/.
CONTENT_FILE_FILTER = 'path:*representations/*/data/*'

# Mime types beyond this many are summarised as a single "other" slice so the
# charts stay readable as the collection grows.
TOP_N_MIME_TYPES = 8

# A submission still waiting to be ingested after this many days is worth flagging.
STALE_SUBMISSION_DAYS = 7

# Dashboard queries are made with a timeout: the page must not hang on Solr.
SOLR_TIMEOUT = 10

MONTHS_ON_CHART = 7


def _solr():
    """Get a Solr client for read-only dashboard queries."""
    return pysolr.Solr(solr_core_url, timeout=SOLR_TIMEOUT)


def last_n_months(count=MONTHS_ON_CHART, today=None):
    """
    Get the last count calendar months, oldest first.

    Stepping by a fixed number of days drifts and makes months repeat or go
    missing, so each step lands on the first of the month explicitly.

    Parameters:
    count (int): How many months to return, including the current one.
    today (datetime): Reference date, defaults to now.

    Returns:
    list: (label, start, end) tuples where the range is half open, start <= d < end.
    """
    today = today or timezone.localtime()
    cursor = today.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    starts = []
    for _ in range(count):
        starts.append(cursor)
        # The day before the first of a month is the last day of the one before it.
        cursor = (cursor - timedelta(days=1)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    starts.reverse()

    months = []
    for start in starts:
        end = (start + timedelta(days=32)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        months.append((start.strftime("%b %Y"), start, end))
    return months


def monthly_package_counts(count=MONTHS_ON_CHART, today=None):
    """
    Get submission and ingest counts per month for the submissions chart.

    Both series are bucketed by the date the package was created, because that is
    the only reliable timestamp on the record: 'last_change' is set on upload, not
    on ingest. The series are therefore nested rather than exclusive, 'ingested'
    counts how many of that month's submissions have reached storage so far.

    Parameters:
    count (int): How many months to report on.
    today (datetime): Reference date, defaults to now.

    Returns:
    dict: 'labels', 'submitted' and 'ingested' lists of equal length.
    """
    months = last_n_months(count, today)

    # Counted with one conditional aggregate per month rather than by grouping on a
    # truncated date: date truncation makes the database do the timezone conversion,
    # which on MySQL needs the timezone tables to be loaded. Comparing against the
    # range bounds works with any database because the bounds are sent as parameters.
    aggregates = {}
    for index, (_label, start, end) in enumerate(months):
        in_month = Q(created__gte=start, created__lt=end)
        aggregates['submitted_%d' % index] = Count('id', filter=in_month)
        aggregates['ingested_%d' % index] = Count('id', filter=in_month & ~Q(storage_dir=''))

    # pylint: disable-next=no-member
    row = InformationPackage.objects.filter(deleted=False).aggregate(**aggregates)

    return {
        'labels': [label for label, _start, _end in months],
        'submitted': [row['submitted_%d' % i] for i in range(len(months))],
        'ingested': [row['ingested_%d' % i] for i in range(len(months))],
    }


def package_stats():
    """
    Get the headline figures about information packages, straight from the database.

    Returns:
    dict: total, stored, pending and stale counts plus the newest stored package date.
    """
    # pylint: disable-next=no-member
    packages = InformationPackage.objects.filter(deleted=False)
    total = packages.count()
    stored = packages.exclude(storage_dir='').count()
    stale_before = timezone.now() - timedelta(days=STALE_SUBMISSION_DAYS)

    return {
        'total': total,
        'stored': stored,
        'pending': total - stored,
        'stale': packages.filter(storage_dir='', created__lt=stale_before).count(),
        'stale_after_days': STALE_SUBMISSION_DAYS,
        'newest_stored': (packages.exclude(storage_dir='')
                          .order_by('-created')
                          .values_list('created', flat=True)
                          .first()),
    }


def content_stats(top_n=TOP_N_MIME_TYPES):
    """
    Get file counts and byte totals per mime type.

    The aggregation is done by Solr rather than by paging documents into Python,
    so the figures cover the whole index instead of the first page of results.

    Parameters:
    top_n (int): How many mime types to report individually before grouping the rest.

    Returns:
    dict: 'available' says whether Solr answered. When it did, 'total_files',
          'total_bytes', 'files_without_size' and a 'types' list of
          {'mime', 'count', 'bytes'} entries, largest first.
    """
    facet = {
        'total_bytes': 'sum(size)',
        'files_with_size': 'countvals(size)',
        'types': {
            'type': 'terms',
            'field': 'content_type',
            'limit': -1,
            'mincount': 1,
            'facet': {'bytes': 'sum(size)'},
        },
    }

    try:
        results = _solr().search('*:*', **{
            'fq': CONTENT_FILE_FILTER,
            'rows': 0,
            'json.facet': json.dumps(facet),
        })
    except Exception as err:  # pysolr raises several unrelated error types
        logger.warning("Dashboard could not read content statistics from Solr: %s", err)
        return {'available': False, 'total_files': 0, 'total_bytes': 0,
                'files_without_size': 0, 'types': []}

    facets = (results.raw_response or {}).get('facets', {})
    total_files = int(facets.get('count', 0))

    types = [{'mime': bucket['val'],
              'count': int(bucket['count']),
              'bytes': int(bucket.get('bytes') or 0)}
             for bucket in facets.get('types', {}).get('buckets', [])]
    types.sort(key=lambda entry: entry['count'], reverse=True)

    return {
        'available': True,
        'total_files': total_files,
        'total_bytes': int(facets.get('total_bytes') or 0),
        # Files indexed without a size, which is what happens when content
        # extraction failed and only a plain document was posted. They are
        # counted in the file totals but contribute nothing to the byte totals.
        'files_without_size': total_files - int(facets.get('files_with_size') or 0),
        'types': group_tail(types, top_n),
    }


def group_tail(types, top_n):
    """
    Collapse everything past the top_n mime types into a single 'other' entry.

    Parameters:
    types (list): Entries of {'mime', 'count', 'bytes'}, largest first.
    top_n (int): How many entries to keep separate.

    Returns:
    list: At most top_n + 1 entries.
    """
    if len(types) <= top_n:
        return types
    head, tail = types[:top_n], types[top_n:]
    head.append({
        'mime': "other (%d types)" % len(tail),
        'count': sum(entry['count'] for entry in tail),
        'bytes': sum(entry['bytes'] for entry in tail),
    })
    return head


def human_bytes(num_bytes):
    """
    Format a byte count for display.

    Parameters:
    num_bytes (int): Number of bytes.

    Returns:
    str: Size with a binary unit suffix, e.g. '1.4 GB'.
    """
    size = float(num_bytes or 0)
    for unit in ('B', 'KB', 'MB', 'GB', 'TB', 'PB'):
        if size < 1024 or unit == 'PB':
            return "%.1f %s" % (size, unit) if unit != 'B' else "%d B" % size
        size /= 1024
    return "%.1f PB" % size


def wordcloud_info(media_root, media_url):
    """
    Get the state of the pre-rendered word cloud image.

    Parameters:
    media_root (str): Filesystem root of the media directory.
    media_url (str): Public URL prefix of the media directory.

    Returns:
    dict: 'url' and 'generated' when the image exists, 'url' None otherwise.
    """
    path = os.path.join(media_root, 'wordcloud', 'wordcloud.png')
    if not os.path.exists(path):
        return {'url': None, 'generated': None}
    generated = datetime.fromtimestamp(os.path.getmtime(path), tz=timezone.get_current_timezone())
    return {'url': "%swordcloud/wordcloud.png" % media_url, 'generated': generated}
