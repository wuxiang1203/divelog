#!/usr/bin/env python3
"""Convert a Subsurface .ssrf export into Lei Lei's DiveLog site format.

The site (wuxiang1203/divelog) is a single index.html with the dive records
embedded as a JS array `const dives = [...]`. This script parses a Subsurface
native XML file and produces records in exactly that format, so new dives can
be appended after each Subsurface update.

Field mapping was derived from:
  - the 150 records already on the site (ground truth for the output format)
  - Subsurface's own writer, core/save-xml.cpp (github.com/subsurface/subsurface)

.ssrf facts used (from save-xml.cpp):
  - <dive number rating visibility tags='A, B' sac='X.XXX l/min'
         watersalinity='1030 g/l' date='YYYY-MM-DD' time='HH:MM:SS'
         duration='M:SS min' divesiteid='...'>
  - children: <buddy> <notes> <suit> <cylinder size='12.087 l'
    description='HP100' o2='30.0%' start='.. bar' end='.. bar' />
    <weightsystem weight='7.3 kg' /> <divetemperature water='.. C' />
    <divecomputer> <depth max mean /> <temperature water /> <water salinity />
    <sample time='M:SS min' depth='.. m' /> </divecomputer>
  - dives are grouped in <trip location='...'>; dives outside a trip are notrip
  - dive sites: <divesites><site uuid name gps='lat lon'>
  - air is o2=0 (no o2 attribute); nitrox writes o2='30.0%'

Site-format rules (verified against all 150 existing records):
  - gas == cylinders[-1]  (the last cylinder in the file)
  - duration_min rounded to 1 decimal; water_temp to 1; sac to 1
  - depths/weights are raw values (mm/1000, g/1000)
  - visibility/rating/buddy/suit/notes/tags are always present
    (null / '' / [] when missing); sac and lat/lon are omitted when unknown
  - samples are kept as-is, [[seconds, depth_m], ...]

Usage:
  python3 convert_ssrf.py dive_log.ssrf            # print new records as JSON
  python3 convert_ssrf.py dive_log.ssrf index.html # append new dives to the site
"""
import json
import re
import sys
import xml.etree.ElementTree as ET

# ---------------------------------------------------------------- helpers

def _num(text, default=None):
    """Parse a Subsurface '12.087 l' / '234.422 bar' / '30.0%' value."""
    if text is None:
        return default
    m = re.match(r'\s*(-?[\d.]+)', str(text))
    return float(m.group(1)) if m else default


def _parse_mmss(text):
    """'60:00 min' or '0:10 min' -> seconds (int)."""
    if not text:
        return None
    m = re.match(r'\s*(\d+):(\d+)', str(text))
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def _round1(v):
    return None if v is None else round(v, 1)


# ---------------------------------------------------------------- parsing

def parse_ssrf(path):
    tree = ET.parse(path)
    root = tree.getroot()

    # dive sites: uuid -> {name, lat, lon}
    sites = {}
    for site in root.findall('./divesites/site'):
        uuid = site.get('uuid')
        gps = site.get('gps') or ''
        lat = lon = None
        parts = gps.split()
        if len(parts) >= 2:
            try:
                lat, lon = float(parts[0]), float(parts[1])
            except ValueError:
                pass
        sites[uuid] = {'name': site.get('name') or '', 'lat': lat, 'lon': lon}

    dives = []

    def parse_dive(el, trip_location):
        number = int(el.get('number')) if el.get('number') else None
        date = el.get('date')
        time = el.get('time')
        duration_s = _parse_mmss(el.get('duration'))

        rating = int(el.get('rating')) if el.get('rating') else None
        visibility = int(el.get('visibility')) if el.get('visibility') else None
        tags = [t.strip() for t in (el.get('tags') or '').split(',') if t.strip()]
        sac = _num((el.get('sac') or '').replace('l/min', ''))
        watersalinity = _num(el.get('watersalinity'))

        buddy = (el.findtext('buddy') or '').strip()
        notes = (el.findtext('notes') or '').strip()
        suit = (el.findtext('suit') or '').strip()

        cylinders = []
        for cyl in el.findall('cylinder'):
            c = {}
            if cyl.get('o2'):
                c['o2'] = _num(cyl.get('o2'))
            if cyl.get('start'):
                c['start_pressure'] = _num(cyl.get('start'))
            if cyl.get('end'):
                c['end_pressure'] = _num(cyl.get('end'))
            c['description'] = cyl.get('description') or ''
            if cyl.get('size'):
                c['volume'] = _num(cyl.get('size'))
            cylinders.append(c)

        weight = 0.0
        for ws in el.findall('weightsystem'):
            weight += _num(ws.get('weight'), 0.0) or 0.0

        # dive computer: first one that carries samples
        dcs = el.findall('divecomputer')
        dc = None
        for cand in dcs:
            if cand.findall('sample'):
                dc = cand
                break
        if dc is None and dcs:
            dc = dcs[0]

        max_depth = mean_depth = None
        water_temp = None
        salinity = watersalinity
        samples = []
        if dc is not None:
            depth_el = dc.find('depth')
            if depth_el is not None:
                max_depth = _num(depth_el.get('max'))
                mean_depth = _num(depth_el.get('mean'))
            temp_el = dc.find('temperature')
            if temp_el is not None and temp_el.get('water'):
                water_temp = _round1(_num(temp_el.get('water')))
            water_el = dc.find('water')
            if water_el is not None and water_el.get('salinity') and salinity is None:
                salinity = _num(water_el.get('salinity'))
            for s in dc.findall('sample'):
                t = _parse_mmss(s.get('time'))
                d = _num(s.get('depth'))
                if t is not None and d is not None:
                    samples.append([t, round(d, 3)])

        # dive-level water temp overrides the computer's
        dt_el = el.find('divetemperature')
        if dt_el is not None and dt_el.get('water'):
            water_temp = _round1(_num(dt_el.get('water')))

        if duration_s is None and samples:
            duration_s = samples[-1][0]
        duration_min = _round1(duration_s / 60.0) if duration_s else None

        if max_depth is None and samples:
            max_depth = round(max(s[1] for s in samples), 3)
        if mean_depth is None and samples:
            mean_depth = round(sum(s[1] for s in samples) / len(samples), 3)

        # SAC: from the file when present, else compute from gas used
        if sac is None and cylinders and duration_min and mean_depth:
            used_l = 0.0
            ok = False
            for c in cylinders:
                if 'start_pressure' in c and 'end_pressure' in c and 'volume' in c:
                    used_l += (c['start_pressure'] - c['end_pressure']) * c['volume']
                    ok = True
            if ok and duration_min > 0:
                sac = round(used_l / (duration_min * (mean_depth / 10.0 + 1.0)), 1)
        elif sac is not None:
            sac = round(sac, 1)

        # site
        site = sites.get(el.get('divesiteid') or '')
        site_name = site['name'] if site else ''
        trip = trip_location or site_name or ''

        rec = {
            'number': number,
            'date': date,
            'time': time,
            'duration_min': duration_min,
            'max_depth': max_depth,
            'mean_depth': mean_depth,
            'samples': samples,
            'trip': trip,
            'tags': tags,
            'rating': rating,
            'visibility': visibility,
            'buddy': buddy,
            'suit': suit,
            'notes': notes,
            'weight': round(weight, 3),
            'salinity': int(salinity) if salinity is not None else 0,
            'water_temp': water_temp,
            'site': site_name,
            'gas': dict(cylinders[-1]) if cylinders else {'description': ''},
            'cylinders': cylinders,
        }
        if site and site['lat'] is not None:
            rec['lat'] = site['lat']
            rec['lon'] = site['lon']
        if sac is not None:
            rec['sac'] = sac
        return rec

    for trip in root.findall('./dives/trip'):
        loc = trip.get('location') or ''
        for d in trip.findall('dive'):
            if d.get('invalid') == '1':
                continue
            dives.append(parse_dive(d, loc))
    for d in root.findall('./dives/dive'):
        if d.get('invalid') == '1':
            continue
        dives.append(parse_dive(d, None))

    dives.sort(key=lambda r: (r['date'] or '', r['time'] or ''))
    return dives


# ---------------------------------------------------------------- site update

def load_site_dives(index_path):
    html = open(index_path, encoding='utf-8').read()
    start = html.index('const dives = [')
    i = html.index('[', start)
    depth = 0
    while True:
        c = html[i]
        if c == '[':
            depth += 1
        elif c == ']':
            depth -= 1
            if depth == 0:
                break
        i += 1
    return html, html.index('[', start), i + 1, json.loads(html[html.index('[', start):i + 1])


def update_site(ssrf_path, index_path):
    new_dives = parse_ssrf(ssrf_path)
    html, a, b, existing = load_site_dives(index_path)
    have_numbers = {r['number'] for r in existing}
    latest = max((r['date'] or '', r['time'] or '') for r in existing)
    fresh = [r for r in new_dives
             if r['number'] not in have_numbers
             and (r['date'] or '', r['time'] or '') > latest]
    if not fresh:
        print(f'No new dives: site already has {len(existing)} dives '
              f'through {latest[0]}; file has {len(new_dives)} dives.')
        return []
    merged = sorted(existing + fresh, key=lambda r: (r['date'] or '', r['time'] or ''))
    new_json = json.dumps(merged, ensure_ascii=False, separators=(',', ':'))
    new_html = html[:a] + new_json + html[b:]
    with open(index_path, 'w', encoding='utf-8') as f:
        f.write(new_html)
    print(f'Added {len(fresh)} dive(s): '
          + ', '.join(f"#{r['number']} {r['date']} {r['site'] or r['trip']}" for r in fresh))
    return fresh


if __name__ == '__main__':
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    if len(sys.argv) >= 3:
        update_site(sys.argv[1], sys.argv[2])
    else:
        dives = parse_ssrf(sys.argv[1])
        print(json.dumps(dives, ensure_ascii=False, indent=1))
