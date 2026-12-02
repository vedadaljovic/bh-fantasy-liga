"""
Player stats scraper using Playwright + Flashscore.
Runs when a gameweek is finished and saves stats for every player who played
"""

import sys
import os
import re

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import app
from models.database import db
from scraper.live_scraper import LEAGUE_URL, FLASHSCORE_SLUG, strip_diacritics


def scrape_match_stats(page, url, match_date):
    page.goto(url)
    page.wait_for_timeout(4000)

    text = page.evaluate('() => document.body.innerText')
    if match_date not in text:
        return None

    events = page.evaluate('''() => {
        const rows = document.querySelectorAll('.smv__participantRow');
        const slug = a => a ? a.getAttribute('href').split('/')[2] : null;
        return [...rows].map(r => {
            const icon = r.querySelector('svg[data-testid]');
            const time = r.querySelector('.smv__timeBox');
            return {
                side:   r.classList.contains('smv__homeParticipant') ? 'home' : 'away',
                minute: time ? parseInt(time.textContent) : 0,
                type:   icon ? (icon.getAttribute('data-icon') || '').replace(/^incidents[-_]/, '').replace('_', '-') : '',
                player: slug(r.querySelector('a.smv__playerName:not(.smv__subDown)')),
                out:    slug(r.querySelector('a.smv__subDown')),
                assist: slug(r.querySelector('.smv__assist a')),
            };
        });
    }''')

    home_sot, away_sot = 0, 0
    sot_match = re.search(r'(\d+)\nShots on target\n(\d+)', text)
    if sot_match:
        home_sot = int(sot_match.group(1))
        away_sot = int(sot_match.group(2))

    lineups_url = url.split('?')[0].rstrip('/') + '/summary/lineups/'
    if '?' in url:
        lineups_url += '?' + url.split('?')[1]
    page.goto(lineups_url)
    page.wait_for_timeout(4000)

    lineups = page.evaluate('''() => {
        const result = {};
        document.querySelectorAll('[class*="wcl-sidesBox"]').forEach(box => {
            const title = box.parentElement.innerText.split('\\n')[0].trim();
            const sides = [...box.querySelectorAll('[class*="wcl-side_"]')]
                .filter(s => s.parentElement.className.includes('wcl-sides_'));
            result[title] = sides.map(s =>
                [...s.querySelectorAll('a[href*="/player/"]')].map(a => a.getAttribute('href').split('/')[2])
            );
        });
        return result;
    }''')

    return {
        'events':   events,
        'starters': lineups.get('STARTING LINEUPS', [[], []]),
        'home_sot': home_sot,
        'away_sot': away_sot,
    }


def get_player(players, side, name):
    key = (side, name)
    if key not in players:
        players[key] = {
            'start':        None,
            'end':          90,
            'goals':        0,
            'assists':      0,
            'yellow_cards': 0,
            'red_cards':    0,
        }
    return players[key]


def calculate_stats(match, home_score, away_score):
    players = {}

    for i, side in enumerate(['home', 'away']):
        if i < len(match['starters']):
            for name in match['starters'][i]:
                get_player(players, side, name)['start'] = 0

    for ev in match['events']:
        if not ev['player']:
            continue
        side   = ev['side']
        minute = ev['minute']

        if ev['type'] == 'substitution':
            get_player(players, side, ev['player'])['start'] = minute
            if ev['out']:
                get_player(players, side, ev['out'])['end'] = minute
        elif ev['type'] in ('goal-soccer', 'penalty-goal'):
            get_player(players, side, ev['player'])['goals'] += 1
            if ev['assist']:
                get_player(players, side, ev['assist'])['assists'] += 1
        elif ev['type'] == 'yellow-card':
            get_player(players, side, ev['player'])['yellow_cards'] += 1
        elif 'red-card' in ev['type']:
            p = get_player(players, side, ev['player'])
            p['red_cards'] += 1
            p['end'] = minute

    conceded = {'home': away_score, 'away': home_score}

    #flashscore doesn't have keeper saves for our league so I did shots on target minus goals
    saves = {
        'home': max(match['away_sot'] - away_score, 0),
        'away': max(match['home_sot'] - home_score, 0),
    }

    stats = {}
    for (side, name), p in players.items():
        minutes = 0
        if p['start'] is not None:
            minutes = max(p['end'] - p['start'], 1)

        stats[(side, name)] = {
            'minutes_played': minutes,
            'goals':          p['goals'],
            'assists':        p['assists'],
            'clean_sheet':    conceded[side] == 0,
            'yellow_cards':   p['yellow_cards'],
            'red_cards':      p['red_cards'],
            'saves':          saves[side] if p['start'] == 0 else 0,
        }
    return stats


def name_parts(name):
    name = strip_diacritics(name).lower()
    return [part for part in re.split(r'[^a-z0-9]+', name) if part]


def find_player(slug, squad):
    slug_parts = slug.split('-')

    same_last_name = []
    for player in squad:
        last = name_parts(player.last_name)
        if last and all(part in slug_parts for part in last):
            same_last_name.append(player)

    same_full_name = []
    for player in same_last_name:
        first = name_parts(player.first_name)
        if first and first[0] in slug_parts:
            same_full_name.append(player)

    if len(same_full_name) == 1:
        return same_full_name[0]
    if len(same_last_name) == 1:
        return same_last_name[0]
    return None


def run(gameweek_id):
    from playwright.sync_api import sync_playwright
    from sqlalchemy import func
    from models.database import Fixture, Player, PlayerGameweekStats
    from services.points_service import calculate_player_points

    fixtures = Fixture.query.filter_by(gameweek_id=gameweek_id, is_finished=True).all()
    print(f'[START] Stats scraper — gameweek {gameweek_id}, {len(fixtures)} finished fixtures')

    failed = 0

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page    = browser.new_page()

        page.goto(LEAGUE_URL + 'results/')
        page.wait_for_timeout(3000)
        links = page.eval_on_selector_all('a[href*="/match/"]', 'els => els.map(e => e.href)')

        for fixture in fixtures:
            home_slug = FLASHSCORE_SLUG.get(fixture.home_team_id)
            away_slug = FLASHSCORE_SLUG.get(fixture.away_team_id)

            match = None
            tried = []
            for href in links:
                if href in tried:
                    continue
                tokens = set(re.split(r'[^a-z0-9]+', strip_diacritics(href.lower())))
                if home_slug in tokens and away_slug in tokens:
                    tried.append(href)
                    match = scrape_match_stats(page, href, fixture.match_date.strftime('%d.%m.%Y'))
                    if match:
                        break

            if not match:
                print(f'[ERROR] Fixture {fixture.id}: match not found on Flashscore')
                failed += 1
                continue

            stats = calculate_stats(match, fixture.home_score or 0, fixture.away_score or 0)
            squads = {
                'home': Player.query.filter_by(team_id=fixture.home_team_id).all(),
                'away': Player.query.filter_by(team_id=fixture.away_team_id).all(),
            }

            PlayerGameweekStats.query.filter_by(fixture_id=fixture.id).delete()

            saved = []
            for (side, slug), row in stats.items():
                player = find_player(slug, squads[side])
                if not player:
                    print(f'[WARN] Fixture {fixture.id}: no player in DB for {slug} ({side})')
                    continue

                if player.position != 'GK':
                    row['saves'] = 0

                db.session.add(PlayerGameweekStats(
                    player_id=player.id,
                    gameweek_id=fixture.gameweek_id,
                    fixture_id=fixture.id,
                    minutes_played=row['minutes_played'],
                    goals=row['goals'],
                    assists=row['assists'],
                    clean_sheet=row['clean_sheet'],
                    yellow_cards=row['yellow_cards'],
                    red_cards=row['red_cards'],
                    saves=row['saves'],
                    points_scored=calculate_player_points(row, player.position),
                ))
                saved.append(player)

            db.session.flush()

            for player in saved:
                total = db.session.query(func.sum(PlayerGameweekStats.points_scored)) \
                    .filter(PlayerGameweekStats.player_id == player.id).scalar()
                player.total_points = total or 0

            db.session.commit()
            print(f'[SAVED] Fixture {fixture.id}: {len(saved)} players')

        browser.close()

    print('[DONE] Stats scraper finished.')
    if failed:
        sys.exit(1)


if __name__ == '__main__':
    with app.app_context():
        run(int(sys.argv[1]))