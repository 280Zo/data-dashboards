{{ config(materialized='view', alias='dashboard_markers') }}

-- The instance seed reference.dashboard_markers, passed through so Superset (which reads only
-- marts) can draw the markers on the trend charts, plus the news-watch log's events (kind
-- news, on every chart). An empty news log adds nothing.
select marker_date, label, kind, scope
from {{ ref('dashboard_markers') }}
union all
select event_date, 'News: ' || headline, 'news', 'all'
from {{ ref('news_watch') }}
