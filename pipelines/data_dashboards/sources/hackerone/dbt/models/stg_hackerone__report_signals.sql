-- What each HackerOne report names that can tie it to another tool's finding: one row per report, from
-- its latest version. CWE, CVE ids and asset come from HackerOne's own fields; the rest is
-- found in the report text by the fixed regular expressions below (method 1). The text is data:
-- it is only matched here, never run or sent anywhere.
--
-- Lists are distinct, byte-sorted and comma-separated (no token can hold a comma); null when
-- empty. signal_counts counts every distinct value found, including any past a cap.
--
-- Sensitive: url_paths (and url_hosts) can hold session tokens, ids or internal names from the
-- report. They stay in staging and correlation; never copy them into a reader-visible mart
-- (marts show flags or counts only).
--
-- * text_cve_ids: CVE-YYYY-NNNN(+) in the text, not glued to letters or digits, upper-cased,
--   left out when HackerOne's cve_ids field already has it.
-- * text_ghsa_ids: GHSA-xxxx-xxxx-xxxx (GitHub advisory ids) in the text, same boundaries,
--   case-insensitive, written GHSA- plus the lower-case id.
-- * url_hosts / url_paths: each http(s) URL's host (letters, digits, _ . -), lower-cased,
--   trailing dot dropped; a user:password@ or token@ prefix before the host is skipped, never
--   kept; the port is dropped. url_paths is that host plus the path, the path running up to the
--   first character that can't be in a bare URL in prose or markdown
--   (space, ? # " ' < > ( ) [ ] { } \ | ^ ` , *), so the query string, fragment and markdown
--   wrappers stay out. Trailing . ; : ! and / are trimmed; a path of "/" or nothing gives a
--   host but no path, and one over 200 characters (pasted payloads) is left out. Links to
--   HackerOne itself and to reference sites (mitre.org, nist.gov, owasp.org) are left out of
--   both. At most 20 of each; for url_hosts, hosts matching an asset_map pattern (macro
--   asset_pattern_matches) are kept first, so correlation's asset match never loses one to
--   the cap.
-- * package_tokens: name@version, lower-cased, without a leading v, at most 20. Only these
--   written forms, so a free-form "jQuery 1.12.4" or "Mozilla/5.0" is not a token:
--     npm       name@1.2[.3][-pre], scoped @scope/name@...; not after a letter, digit, . _ - / @
--               and not followed by a letter, digit or another .part, so emails, @mentions,
--               user@IP and user@1password.com don't match.
--     Maven     group.id:artifact-id:version, the group dotted; written group.id:artifact-id@version.
--               A host:port or a clock time doesn't match (the artifact starts with a letter).
--     PyPI      name==version, no spaces, the name at least two characters, not === or ==5.
--     Go        domain.tld/path@vX.Y.Z or go.mod's "domain.tld/path vX.Y.Z"; not inside a URL.
--     NuGet     <PackageReference Include="Name" Version="X.Y"> and Install-Package Name -Version X.Y.
--     RubyGems  gem 'name', 'X.Y' (a ~>, >= or = constraint dropped).
{% set token_cap = 20 %}
{% set path_cap = 20 %}
with latest as (
    select distinct on (report_id)
        report_id, cwe, cve_ids, asset_identifier, asset_type, report_text
    from {{ ref('stg_hackerone__reports') }}
    order by report_id, {{ hackerone_version_order() }}
),

texts as (
    select report_id, report_text as txt from latest where report_text is not null
),

text_cves as (
    select distinct t.report_id, upper(m[1]) as cve_id
    from texts t,
        regexp_matches(t.txt, '(?<![[:alnum:]_])(cve-[0-9]{4}-[0-9]{4,})(?![[:alnum:]_])', 'gi') m
),

text_ghsas as (
    select distinct t.report_id, 'GHSA-' || lower(m[1]) as ghsa_id
    from texts t,
        regexp_matches(t.txt,
            '(?<![[:alnum:]_])ghsa-([0-9a-z]{4}-[0-9a-z]{4}-[0-9a-z]{4})(?![[:alnum:]_])', 'gi') m
),

url_hits as (
    select report_id, host, path
    from (
        select t.report_id,
            rtrim(lower(m[1]), '.') as host,
            regexp_replace(coalesce(m[2], ''), '[.;:!/]+$', '') as path
        from texts t,
            regexp_matches(t.txt,
                'https?://(?:[^][[:space:]/?#@"''<>(){}\\|^`,*]+@)?([a-z0-9_.-]+)(?::[0-9]+)?(/[^][[:space:]?#"''<>(){}\\|^`,*]*)?',
                'gi') m
    ) u
    where host <> ''
      and host !~ '^(.*\.)?(hackerone\.com|hackerone-user-content\.com|mitre\.org|nist\.gov|owasp\.org)$'
),

url_host_hits as (
    select distinct report_id, host from url_hits
),

url_path_hits as (
    select distinct report_id, host || path as path
    from url_hits
    where path <> '' and length(path) <= 200
),

package_hits as (
    select distinct report_id, lower(name) || '@' || version as token
    from (
        select t.report_id, m[1] as name, m[2] as version
        from texts t, regexp_matches(t.txt,
            '(?<![[:alnum:]_.@/-])((?:@[a-z0-9][a-z0-9_.-]*/)?[a-z0-9][a-z0-9_.-]*)@v?([0-9]+\.[0-9]+(?:\.[0-9]+)?(?:-[0-9a-z]+(?:\.[0-9a-z]+)*)?)(?![[:alnum:]_@]|\.[[:alnum:]])',
            'gi') m
        union all
        select t.report_id, m[1] || ':' || m[2], m[3]
        from texts t, regexp_matches(t.txt,
            '(?<![[:alnum:]_.:-])([a-z][a-z0-9_-]*(?:\.[a-z][a-z0-9_-]*)+):([a-z][a-z0-9_.-]*):v?([0-9]+(?:\.[0-9]+)+(?:[.-][0-9a-z]+)*)(?![[:alnum:]_])',
            'gi') m
        union all
        select t.report_id, m[1], m[2]
        from texts t, regexp_matches(t.txt,
            '(?<![[:alnum:]_.-])([a-z][a-z0-9_.-]+)==v?([0-9]+(?:\.[0-9]+)+(?:[.+-]?[0-9a-z]+)*)(?![[:alnum:]_=])',
            'gi') m
        union all
        select t.report_id, m[1], m[2]
        from texts t, regexp_matches(t.txt,
            '(?<![[:alnum:]_./-])([a-z0-9-]+(?:\.[a-z0-9-]+)+(?:/[a-z0-9_.~-]+)+)(?:@| +)v([0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9a-z]+(?:\.[0-9a-z]+)*)?)(?![[:alnum:]_])',
            'gi') m
        union all
        select t.report_id, m[1], m[2]
        from texts t, regexp_matches(t.txt,
            'PackageReference\s+Include="([a-z0-9_.-]+)"\s+Version="v?([0-9]+(?:\.[0-9]+)+(?:[.-][0-9a-z]+)*)"',
            'gi') m
        union all
        select t.report_id, m[1], m[2]
        from texts t, regexp_matches(t.txt,
            'Install-Package\s+([a-z0-9_.-]+)\s+-Version\s+v?([0-9]+(?:\.[0-9]+)+(?:[.-][0-9a-z]+)*)(?![[:alnum:]_])',
            'gi') m
        union all
        select t.report_id, m[1], m[2]
        from texts t, regexp_matches(t.txt,
            '\mgem\s+[''"]([a-z0-9_.-]+)[''"]\s*,\s*[''"](?:[~<>=]+\s*)?v?([0-9]+(?:\.[0-9]+)+(?:[.-][0-9a-z]+)*)[''"]',
            'gi') m
    ) p
),

cve_agg as (
    select c.report_id,
        string_agg(c.cve_id, ',' order by c.cve_id collate "C") as text_cve_ids,
        count(*) as n
    from text_cves c
    join latest l using (report_id)
    where not c.cve_id = any(string_to_array(coalesce(l.cve_ids, ''), ','))
    group by c.report_id
),

ghsa_agg as (
    select report_id,
        string_agg(ghsa_id, ',' order by ghsa_id collate "C") as text_ghsa_ids,
        count(*) as n
    from text_ghsas
    group by report_id
),

mapped_hosts as (
    select distinct h.report_id, h.host
    from url_host_hits h
    join {{ ref('asset_map') }} a
      on {{ asset_pattern_matches('h.host', 'lower(trim(a.h1_asset_pattern))') }}
),

host_agg as (
    select report_id,
        string_agg(host, ',' order by host collate "C") filter (where rn <= {{ path_cap }}) as url_hosts,
        count(*) as n
    from (select h.*,
              row_number() over (partition by h.report_id
                                 order by m.host is null, h.host collate "C") as rn
          from url_host_hits h
          left join mapped_hosts m using (report_id, host)) h
    group by report_id
),

url_agg as (
    select report_id,
        string_agg(path, ',' order by path collate "C") filter (where rn <= {{ path_cap }}) as url_paths,
        count(*) as n
    from (select *, row_number() over (partition by report_id order by path collate "C") as rn
          from url_path_hits) u
    group by report_id
),

package_agg as (
    select report_id,
        string_agg(token, ',' order by token collate "C") filter (where rn <= {{ token_cap }}) as package_tokens,
        count(*) as n
    from (select *, row_number() over (partition by report_id order by token collate "C") as rn
          from package_hits) p
    group by report_id
)

select
    l.report_id,
    l.cwe,
    l.cve_ids,
    c.text_cve_ids,
    g.text_ghsa_ids,
    l.asset_identifier,
    l.asset_type,
    h.url_hosts,
    u.url_paths,
    p.package_tokens,
    jsonb_build_object(
        'cwe',       (l.cwe is not null)::int,
        'cve',       coalesce(cardinality(string_to_array(l.cve_ids, ',')), 0),
        'text_cve',  coalesce(c.n, 0),
        'text_ghsa', coalesce(g.n, 0),
        'asset',     (l.asset_identifier is not null)::int,
        'url_host',  coalesce(h.n, 0),
        'url_path',  coalesce(u.n, 0),
        'package',   coalesce(p.n, 0)
    )                                   as signal_counts
from latest l
left join cve_agg c using (report_id)
left join ghsa_agg g using (report_id)
left join host_agg h using (report_id)
left join url_agg u using (report_id)
left join package_agg p using (report_id)
