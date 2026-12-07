"""Real browser regressions for the desktop-derived table and slow connections."""
import argparse
import json
import os
import re
from pathlib import Path
import socket
import subprocess
import sys
import time
import urllib.request
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from mobile_checks import check_timed_mobile

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / '.artifacts'

# One late auth and one withheld update exercise recovery over real sockets.
# The move is still delivered to the server once; only its first browser update
# is withheld. All protocol/auth/engine validation remains enabled.
FAULTS = """(() => {
  window.uiWire = { actions: 0, syncs: 0, retries: 0, deals: [], snapshots: [], rematches: {} };
  window.uiAudio = { contexts: 0, started: 0, active: 0, peak: 0, cutOff: 0 };
  const Audio = window.AudioContext;
  window.AudioContext = class extends Audio {
    constructor(...args) { super(...args); window.uiAudio.contexts++; }
    track(source) {
      const start = source.start.bind(source);
      source.start = (...args) => {
        window.uiAudio.started++; window.uiAudio.active++;
        window.uiAudio.peak = Math.max(window.uiAudio.peak, window.uiAudio.active);
        return start(...args);
      };
      const stop = source.stop.bind(source);
      source.stop = (...args) => { if (!args.length) window.uiAudio.cutOff++; return stop(...args); };
      source.addEventListener('ended', () => window.uiAudio.active--);
      return source;
    }
    createOscillator() { return this.track(super.createOscillator()); }
    createBufferSource() { return this.track(super.createBufferSource()); }
  };
  window.WebSocket = new Proxy(window.WebSocket, { construct(Target, args) {
    const ws = Reflect.construct(Target, args);
    window.uiSocket = ws;
    const send = ws.send.bind(ws);
    ws.send = value => {
      const data = JSON.parse(value);
      if (data.type === 'action') window.uiWire.actions++;
      if (data.type === 'sync') window.uiWire.syncs++;
      if (data.type === 'auth' && sessionStorage.getItem('delay-first-auth')) {
        sessionStorage.removeItem('delay-first-auth');
        setTimeout(() => { if (ws.readyState === 1) send(value); }, 900);
      } else send(value);
    };
    let handler;
    Object.defineProperty(ws, 'onmessage', {
      get: () => handler,
      set: callback => {
        handler = callback;
        ws.addEventListener('message', event => {
          const data = JSON.parse(event.data);
          if (data.type === 'retry') window.uiWire.retries++;
          if (data.type === 'patch' && window.holdNextPatch) {
            window.holdNextPatch = false; return;
          }
          const before = document.querySelectorAll('#my-player .number-card').length;
          callback(event);
          if (window.uiMuteOnResult && data.changes?.phase === 'GAMEOVER') {
            window.uiMuteOnResult = false;
            document.getElementById('sound-toggle').click();
          }
          if (data.type === 'state') window.uiWire.snapshots.push(
            [...document.querySelectorAll('.number-card')].reduce((sum, node) => sum + node.getAnimations().length, 0));
          for (const player of data.players || []) if ('rematch' in player) window.uiWire.rematches[player.id] = player.rematch;
          const cards = document.querySelectorAll('#my-player .number-card');
          if (before > 0 && cards.length > before) {
            const card = cards[cards.length-1];
            window.uiWire.deals.push({opacity:getComputedStyle(card).opacity,
              value:card.querySelector('.card-number').textContent,
              animations:card.getAnimations().map(a=>({duration:a.effect.getTiming().duration,delay:a.effect.getTiming().delay}))});
          }
        });
      }
    });
    return ws;
  }});
})();"""


def wait_for_probe(page, predicate):
    # Compile our test predicate once through Playwright's evaluation API.
    # Re-evaluating a string on every wait_for_function tick can hit the site's
    # strict CSP when a WAN response arrives after the first observation.
    page.evaluate('''() => new Promise((resolve, reject) => {
      const ready = (''' + predicate + ''');
      const timer = setInterval(check, 25);
      const timeout = setTimeout(() => { clearInterval(timer); reject('Probe timed out'); }, 10000);
      function check() {
        if (!ready()) return;
        clearInterval(timer); clearTimeout(timeout); resolve();
      }
      check();
    })''')


def held_count(page):
    return int(page.locator('#trump-count').inner_text().split('/')[0].strip())


def mouse_drag(page, dx, dy, path=None):
    bounds = page.locator('.trump-card').first.bounding_box()
    x, y = bounds['x'] + bounds['width'] / 2, bounds['y'] + bounds['height'] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    if path:
        for px, py in path:
            page.mouse.move(x + px, y + py, steps=3)
    page.mouse.move(x + dx, y + dy, steps=5)
    ghost = page.locator('.drag-ghost').bounding_box()
    assert ghost and ghost['width'] <= 140 and ghost['height'] <= 140, 'Drag feedback must remain card-sized'
    page.mouse.up()


def touch_drag(page, dx, dy, path=None):
    bounds = page.locator('.trump-card').first.bounding_box()
    x, y = bounds['x'] + bounds['width'] / 2, bounds['y'] + bounds['height'] / 2
    cdp = page.context.new_cdp_session(page)
    try:
        cdp.send('Input.dispatchTouchEvent', {'type': 'touchStart', 'touchPoints': [{'x': x, 'y': y}]})
        points = path or [(dx * step / 5, dy * step / 5) for step in range(1, 6)]
        for px, py in [*points, (dx, dy)]:
            cdp.send('Input.dispatchTouchEvent', {'type': 'touchMove', 'touchPoints': [{'x': x + px, 'y': y + py}]})
        cdp.send('Input.dispatchTouchEvent', {'type': 'touchEnd', 'touchPoints': []})
    finally:
        cdp.detach()


def assert_count(page, expected):
    expect(page.locator('#trump-count')).to_contain_text(f'{expected} /')


def check_usability(url, short_auth=True, network=False):
    OUT.mkdir(exist_ok=True)
    errors = []
    report = {'viewports': [], 'gestures': [], 'recovery': {}}
    with sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            a = browser.new_page(viewport={'width': 1440, 'height': 900}, has_touch=True)
            b = browser.new_page(viewport={'width': 1366, 'height': 768})
            for page in [a, b]:
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.on('console', lambda message: errors.append(message.text) if message.type == 'error' else None)
                page.add_init_script(FAULTS)
                page.goto(url)
            for width, height in [(1440, 900), (1366, 768), (390, 844)]:
                a.set_viewport_size({'width': width, 'height': height})
                expect(a.locator('#create-room')).to_be_enabled()
                home = a.evaluate('''() => ({
                  scrollWidth:document.documentElement.scrollWidth,
                  scrollHeight:document.documentElement.scrollHeight,
                  create:document.getElementById('create-room').getBoundingClientRect().bottom,
                  solo:document.getElementById('solo-open').getBoundingClientRect().bottom
                })''')
                assert home['scrollWidth'] == width, home
                assert home['create'] <= height and home['solo'] <= height, home
                if width > 760:
                    assert home['scrollHeight'] <= height, home
                a.screenshot(path=str(OUT / f'web-home-{width}x{height}.png'), animations='disabled')
            a.set_viewport_size({'width': 1440, 'height': 900})
            config = json.loads((ROOT / 'config.json').read_text(encoding='utf-8-sig'))
            config['game_settings'].update(max_hp=2, initial_trumps_count=8,
                                           round_reward_trumps_count=0, number_card_draw_probability=0)
            config['trump_weights'] = {k: 0 for k, v in config['trump_weights'].items() if isinstance(v, (int, float))}
            config['trump_weights']['Add 1'] = 1
            created = a.request.post(url + '/api/rooms', data={
                'name': '布局测试房主', 'config': config,
                'timer': {'enabled': False, 'settlement_seconds': .2}})
            assert created.ok, created.text()
            host = created.json()
            joined = b.request.post(url + f"/api/rooms/{host['room']}/join", data={'name': '布局测试对手'})
            assert joined.ok, joined.text()
            prefix = urlsplit(url).path.rstrip('/')
            seat_key = prefix + '/noir-seat' if prefix else 'noir-seat'
            for page, seat in [(a, host), (b, joined.json())]:
                page.evaluate('([key, seat]) => sessionStorage.setItem(key, JSON.stringify(seat))',
                              [seat_key, seat])
                if page is a and short_auth:
                    page.evaluate("sessionStorage.setItem('delay-first-auth', 'yes')")
                page.goto(url + '/?room=' + seat['room'])
                expect(page.locator('#ready')).to_be_enabled(timeout=10000)
            assert a.evaluate('window.uiWire.retries') == (1 if short_auth else 0)
            report['recovery']['auth_timeout'] = 'same reserved seat recovered automatically' if short_auth else 'production auth threshold unchanged'
            for page in (a, b):
                expect(page.locator('#lobby-players .lobby-seat').nth(1)).to_contain_text('已入座')
            expect(a.locator('#lobby h2')).to_have_text('准备开始')
            expect(a.locator('#lobby-settings dd')).to_have_text(['21', '2', '1–11', '不限时'])
            for width, height in [(1440, 900), (390, 844)]:
                a.set_viewport_size({'width': width, 'height': height})
                lobby = a.locator('#lobby').bounding_box()
                assert lobby['height'] < (340 if width > 760 else 480), lobby
                assert a.locator('#ready').bounding_box()['y'] < height, lobby
                assert a.evaluate('document.documentElement.scrollWidth') == width
                a.screenshot(path=str(OUT / f'web-lobby-{width}x{height}.png'), animations='disabled')
            a.set_viewport_size({'width': 1440, 'height': 900})
            a.locator('#ready').click()
            expect(b.locator('#lobby-players .lobby-seat').first).to_contain_text('已准备')
            b.locator('#ready').click()
            expect(a.locator('#game')).to_be_visible()
            expect(a.locator('#stay')).to_be_enabled()
            assert_count(a, 8)
            expect(a.locator('#my-player')).to_have_class(re.compile(r'\bturn-focus\b'))
            expect(a.locator('#my-player .player-name')).to_have_text('轮到你')
            expect(b.locator('#my-player')).not_to_have_class(re.compile(r'\bturn-focus\b'))
            expect(a.locator('.trump-detail')).to_be_hidden()
            expect(a.locator('.field-effects')).to_be_visible()
            expect(a.locator('.empty-effects')).to_have_count(1)

            # An opponent update must leave an unchanged hand attached, focused,
            # and usable by the keyboard. Count DOM churn as well as focus loss.
            a.locator('.trump-card').first.click()
            a.evaluate('''() => {
              window.heldButton = document.querySelector('.trump-card');
              window.handChanges = 0;
              new MutationObserver(records => {
                window.handChanges += records.filter(r => r.type === 'childList').length;
              }).observe(document.getElementById('trump-hand'), {childList: true});
              window.surfaceChanges = 0;
              const observer = new MutationObserver(records => window.surfaceChanges += records.length);
              for (const selector of ['.player-heading','.number-cards','.total','#match-clocks','#field-trumps']) {
                for (const node of document.querySelectorAll(selector)) observer.observe(node, {childList:true,subtree:true});
              }
            }''')
            b.locator('#offer-draw').click()
            expect(a.locator('#draw-request')).to_be_visible()
            assert a.evaluate('document.activeElement === window.heldButton'), 'An unchanged hand lost keyboard focus'
            assert a.evaluate('window.handChanges') == 0, 'An unrelated patch rebuilt the hand'
            a.wait_for_timeout(1100)
            assert a.evaluate('window.surfaceChanges') == 0, 'An unrelated update or idle timer rebuilt unchanged table content'
            a.locator('#decline-draw').click()
            expect(a.locator('#draw-request')).to_be_hidden()
            report['stable_hand'] = {'keyboard_focus': True, 'unrelated_patch_child_changes': 0, 'unchanged_surface_child_changes': 0}

            # Hover must not move the hit target away from a pointer at its edge.
            # A lift-on-hover can alternate enter/leave forever in Chromium.
            a.keyboard.press('Escape')
            a.mouse.move(0, 0)
            a.wait_for_timeout(150)
            card = a.locator('.trump-card').first.bounding_box()
            a.mouse.move(card['x'] + card['width'] / 2, card['y'] + card['height'] - 1)
            positions = a.evaluate('''() => new Promise(resolve => {
              const ys=[];
              function sample() {
                ys.push(document.querySelector('.trump-card').getBoundingClientRect().y);
                if(ys.length<24) requestAnimationFrame(sample); else resolve(ys);
              }
              requestAnimationFrame(sample);
            })''')
            assert max(positions) - min(positions) < .5, ('hover moved its hit target', positions)
            report['stable_hand']['edge_hover_motion_px'] = max(positions) - min(positions)

            for width, height in [(1920, 1080), (1440, 900), (1366, 768), (390, 844), (360, 640), (320, 568), (844, 390), (667, 375), (568, 320)]:
                print(f'Checking table at {width}x{height}', flush=True)
                a.set_viewport_size({'width': width, 'height': height})
                a.wait_for_timeout(80)
                before_select = a.locator('#hit').bounding_box()
                try:
                    a.locator('.trump-card').first.click(timeout=5000)
                except Exception:
                    # Retain the actual geometry if a browser cannot find two
                    # stable frames; this distinguishes layout motion from I/O.
                    frames = a.evaluate('''() => new Promise(resolve => {
                      const frames=[];
                      function sample() {
                        frames.push(Object.fromEntries(['#game','.table','.trump-panel','.trump-card','.game-console','.game-hud'].map(selector=>{
                          const n=document.querySelector(selector),r=n.getBoundingClientRect(),s=getComputedStyle(n);
                          return [selector,{x:r.x,y:r.y,w:r.width,h:r.height,rows:s.gridTemplateRows,transform:s.transform}];
                        })));
                        if(frames.length<8) requestAnimationFrame(sample); else resolve(frames);
                      }
                      requestAnimationFrame(sample);
                    })''')
                    print('UNSTABLE TABLE', width, height, json.dumps(frames), flush=True)
                    raise
                geometry = a.evaluate("""() => {
                  const ids = ['play-drop', 'opponent', 'my-player', 'trump-hand', 'hit', 'stay', 'match-clocks', 'stake-label'];
                  return {width: innerWidth, height: innerHeight,
                    documentWidth: document.documentElement.scrollWidth,
                    documentHeight: document.documentElement.scrollHeight,
                    bounds: Object.fromEntries(ids.map(id => {
                      const r = document.getElementById(id).getBoundingClientRect();
                      return [id, {x:r.x, y:r.y, right:r.right, bottom:r.bottom, width:r.width, height:r.height}];
                    }))};
                }""")
                assert geometry['documentWidth'] <= width, geometry
                assert geometry['documentHeight'] <= height, geometry
                for name, bounds in geometry['bounds'].items():
                    if name == 'match-clocks' and (width <= 760 or height <= 520):
                        assert bounds['width'] == 0 and bounds['height'] == 0, 'Untimed mobile games must not reserve an empty clock panel'
                        continue
                    assert bounds['width'] > 0 and bounds['height'] > 0, (name, geometry)
                    assert bounds['x'] >= 0 and bounds['y'] >= 0 and bounds['right'] <= width + 1 and bounds['bottom'] <= height + 1, (name, geometry)
                table = geometry['bounds']['play-drop']
                for name in ['opponent', 'my-player']:
                    bounds = geometry['bounds'][name]
                    assert bounds['y'] >= table['y'] and bounds['bottom'] <= table['bottom'], ('table clips', name, geometry)
                quality = a.evaluate("""() => {
                  const card=document.querySelector('#my-player .number-card'), hit=document.getElementById('hit');
                  return {numberHeight:card.getBoundingClientRect().height,
                    titleFont:parseFloat(getComputedStyle(document.querySelector('.trump-card strong')).fontSize),
                    numberFont:parseFloat(getComputedStyle(card.querySelector('.card-number')).fontSize),
                    actionGap:hit.getBoundingClientRect().top-card.getBoundingClientRect().bottom,
                    selectable:getComputedStyle(document.getElementById('game')).userSelect,
                    overlayFree:['hit','stay'].every(id=>{const button=document.getElementById(id),r=button.getBoundingClientRect(),point=document.elementFromPoint(r.x+r.width/2,r.y+r.height/2); return button===point || button.contains(point);})};
                }""")
                a.screenshot(path=str(OUT / f'mobile-review-{width}x{height}.png'), animations='disabled')
                assert quality['selectable'] == 'none', quality
                assert quality['overlayFree'], quality
                if width > 760 and height > 520:
                    assert geometry['bounds']['hit']['x'] >= table['right'], geometry
                    assert abs(geometry['bounds']['hit']['y'] - before_select['y']) < 1, geometry
                    assert geometry['bounds']['hit']['y'] >= geometry['bounds']['my-player']['y'] - 50, geometry
                else:
                    assert quality['actionGap'] >= 0 or height <= 520, quality
                assert quality['titleFont'] >= (16 if width <= 760 else 17), quality
                # Dedicated clocks/stakes share the small-screen viewport;
                # require readable glyphs as well as a visible card surface.
                assert quality['numberHeight'] >= (110 if width > 760 and height > 520 else 85 if height > 700 else 60 if height > 520 else 44), (geometry, quality)
                assert quality['numberFont'] >= (24 if width <= 360 else 28 if height > 520 else 22), quality
                geometry['quality'] = quality
                report['viewports'].append(geometry)
                if (width, height) in [(1440, 900), (390, 844), (844, 390)]:
                    a.keyboard.press('Escape')
                    a.screenshot(path=str(OUT / f'web-ui-{width}x{height}.png'), animations='disabled')
                    a.locator('.trump-card').first.click()
                    a.screenshot(path=str(OUT / f'web-ui-detail-{width}x{height}.png'), animations='disabled')

            a.set_viewport_size({'width': 1440, 'height': 900})
            assert a.evaluate('window.uiAudio.contexts') == 0, 'Sound must be opt-in, with no idle audio engine'
            a.locator('#sound-toggle').click()
            expect(a.locator('#sound-toggle')).to_have_attribute('aria-pressed', 'true')
            wait_for_probe(a, '() => window.uiAudio.started > 0')
            expect(a.locator('.trump-card')).to_have_count(6)
            a.locator('#hand-next').click()
            expect(a.locator('.trump-card')).to_have_count(2)
            assert a.locator('.trump-card').first.get_attribute('data-index') == '6'
            a.locator('#hand-prev').click()
            before = held_count(a)
            mouse_drag(a, 8, -6)
            a.wait_for_timeout(150)
            assert held_count(a) == before, 'A small accidental movement must not play a card'
            mouse_drag(a, -60, 30)
            a.wait_for_timeout(150)
            assert held_count(a) == before, 'Left/down movement must not discard'
            mouse_drag(a, 0, -40)
            a.wait_for_timeout(150)
            assert held_count(a) == before, 'Lifting a card outside the table must not play it'
            mouse_drag(a, 60, 0)
            a.wait_for_timeout(150)
            assert held_count(a) == before, 'A short right drag must not discard'
            mouse_drag(a, 0, 0, path=[(80, -60), (120, -80), (20, -12)])
            a.wait_for_timeout(150)
            assert held_count(a) == before, 'Returning a curved drag to the hand must cancel'
            card = a.locator('.trump-card').first.bounding_box()
            table = a.locator('#play-drop').bounding_box()
            y = card['y'] + card['height'] / 2
            a.mouse.move(card['x'] + 5, y); a.mouse.down()
            a.mouse.move(card['x'] + card['width'] - 5, y, steps=5); a.mouse.up()
            a.wait_for_timeout(150)
            assert held_count(a) == before, 'Moving within the original card must cancel even from an edge grab'
            dx = table['x'] + table['width'] - 24 - (card['x'] + card['width'] / 2)
            dy = table['y'] + table['height'] - 12 - (card['y'] + card['height'] / 2)
            mouse_drag(a, 12, -28, path=[(dx, dy)])
            a.wait_for_timeout(150)
            assert held_count(a) == before, 'Entering the table then returning near the card must cancel'
            mouse_drag(a, 0, table['y'] + table['height'] + 4 - (card['y'] + card['height'] / 2))
            a.wait_for_timeout(150)
            assert held_count(a) == before, 'Dropping just outside the table must not play'
            assert abs(dx) > -dy * 4, 'Exercise a table drop outside the upward gesture cone'
            mouse_drag(a, dx, dy, path=[(dx * .25, 15), (dx * .65, dy * .3)])
            assert_count(a, before - 1)
            expect(a.locator('#field-trumps .effect')).to_have_count(1)
            expect(a.locator('#stake-label > div').first.locator('strong')).to_have_text('2')
            a.locator('#offer-draw').click()
            expect(b.locator('#draw-request')).to_be_visible()
            a.locator('#field-trumps .effect').first.focus()
            a.evaluate("window.heldEffect = document.querySelector('#field-trumps .effect')")
            b.locator('#decline-draw').click()
            expect(a.locator('#events li').first).to_contain_text('拒绝求和')
            assert a.evaluate('document.activeElement === window.heldEffect'), 'An unchanged field card lost keyboard focus'
            report['gestures'].append('mouse: wide curved table drop plays once; returning to hand cancels')
            a.locator('.trump-card').first.click()
            expect(a.locator('#stay')).to_be_enabled()
            mouse_drag(a, 120, 0)
            assert_count(a, before - 2)
            report['gestures'].append('mouse: right120px discards; short right drags cancel')

            a.set_viewport_size({'width': 390, 'height': 844})
            expect(a.locator('.trump-card')).to_have_count(3)
            a.locator('.trump-card').first.click()
            expect(a.locator('#stay')).to_be_enabled()
            touch_drag(a, 64, 0)
            a.wait_for_timeout(150)
            assert held_count(a) == before - 2, 'A short touch drag must not discard'
            card = a.locator('.trump-card').first.bounding_box()
            table = a.locator('#play-drop').bounding_box()
            dy = table['y'] + table['height'] - 12 - (card['y'] + card['height'] / 2)
            touch_drag(a, 12, -24, path=[(92, dy)])
            a.wait_for_timeout(150)
            assert held_count(a) == before - 2, 'Returning a touch drag from the table must cancel'
            touch_drag(a, 92, dy, path=[(16, 8), (48, -4), (76, dy / 2)])
            assert_count(a, before - 3)
            report['gestures'].append('touch: curved table drop plays once; returning to hand cancels')
            a.locator('.trump-card').first.click()
            expect(a.locator('#stay')).to_be_enabled()
            touch_drag(a, 104, 0)
            assert_count(a, before - 4)
            report['gestures'].append('touch: right104px discards; no accidental hand scrolling')
            assert a.evaluate('scrollY') == 0

            # Active field cards also consume space: controls must remain
            # inside the table's clipping bounds, not just inside the viewport.
            for width, height in [(320, 568), (390, 844), (844, 390), (1366, 768)]:
                a.set_viewport_size({'width': width, 'height': height})
                a.wait_for_timeout(80)
                visible = a.evaluate("""() => {
                  const table=document.getElementById('play-drop').getBoundingClientRect();
                  return ['hit','stay'].map(id=>{
                    const r=document.getElementById(id).getBoundingClientRect();
                    return {id,top:r.top,bottom:r.bottom,tableTop:0,tableBottom:innerHeight};
                  });
                }""")
                assert all(v['top'] >= v['tableTop'] and v['bottom'] <= v['tableBottom'] for v in visible), visible
            a.set_viewport_size({'width': 390, 'height': 844})

            a.locator('.trump-card').first.click()
            expect(a.locator('#stay')).to_be_enabled()
            a.evaluate('window.holdNextPatch = true')
            old_actions = a.evaluate('window.uiWire.actions')
            started = time.monotonic()
            a.locator('.trump-card').first.press('ArrowRight')
            # The slow hint exists only between the 1s notice and 1.5s sync;
            # assertion backoff can skip that window. Observe the mutation itself,
            # without polling via eval (which the production CSP forbids).
            busy = a.evaluate('''() => new Promise((resolve, reject) => {
              const hint = document.getElementById('turn-hint');
              const observer = new MutationObserver(read);
              const timeout = setTimeout(() => { observer.disconnect(); reject('Missing slow confirmation'); }, 5000);
              function read() {
                if (!hint.textContent.includes('正在确认弃牌')) return;
                observer.disconnect(); clearTimeout(timeout);
                resolve(document.querySelector('.trump-card.pending')?.getAttribute('aria-busy'));
              }
              observer.observe(hint, {childList:true}); read();
            })''')
            assert busy == 'true'
            assert_count(a, before - 5)
            a.locator('.trump-card').first.click()
            expect(a.locator('#stay')).to_be_enabled()
            assert a.evaluate('window.uiWire.actions') == old_actions + 1, 'Recovery must not replay the move'
            assert a.evaluate('window.uiWire.syncs') >= 1
            report['recovery']['withheld_update_seconds'] = round(time.monotonic() - started, 3)
            report['recovery']['move_count'] = 'one accepted discard; no replay'

            # Chain actual controls on each confirmed hand change, without a
            # half-second cooldown or stale index/revision replay.
            old_actions = a.evaluate('window.uiWire.actions')
            rapid = a.evaluate("""() => new Promise((resolve,reject) => {
              const counter=document.getElementById('trump-count'), times=[];
              const start=performance.now();
              const observer=new MutationObserver(()=>{
                const remaining=parseInt(counter.textContent);
                times.push(performance.now()-start);
                if(!remaining) {observer.disconnect();clearTimeout(timeout);resolve(times);}
                else next();
              });
              const next=()=>{
                const card=document.querySelector('.trump-card');
                card.focus();card.click();
                if(document.getElementById('stay').disabled) {observer.disconnect();reject('Fresh revision stayed locked');return;}
                document.dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowRight',bubbles:true}));
                document.dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowRight',bubbles:true})); // One outstanding command only.
              };
              const timeout=setTimeout(()=>{observer.disconnect();reject('Rapid actions stalled');},5000);
              observer.observe(counter,{childList:true});next();
            })""")
            rtt = a.evaluate("Number(document.getElementById('connection').textContent.match(/(\\d+)ms/)?.[1])") if network else 0
            if network:
                assert rtt > 0, 'A measured RTT is required for network acceptance'
            # Keep the local 400ms regression. Remote confirmed actions also
            # include three real round trips; do not call that UI cooldown.
            budget = 400 + 3*rtt
            assert len(rapid) == 3 and rapid[-1] < budget, (rapid, rtt, budget)
            report['rapid_network_rtt_ms'] = rtt
            report['rapid_budget_ms'] = budget
            assert a.evaluate('window.uiWire.actions') == old_actions + 3
            assert_count(a, 0)
            expect(a.locator('.trump-detail')).to_be_hidden()
            expect(a.locator('#trump-hand')).to_be_hidden()
            expect(a.locator('.hand-pages')).to_be_hidden()
            assert a.locator('.trump-panel').bounding_box()['height'] <= 42
            report['rapid_discards_ms'] = rapid
            wait_for_probe(a, '() => window.uiAudio.active === 0')
            assert a.evaluate('window.uiAudio.peak') <= 12, 'Rapid moves must not accumulate audio'
            a.locator('#hit').click()
            expect(b.locator('#stay')).to_be_enabled()
            expect(a.locator('#my-player')).not_to_have_class(re.compile(r'\bturn-focus\b'))
            expect(a.locator('#my-player .player-name')).to_have_text('你')
            expect(b.locator('#my-player')).to_have_class(re.compile(r'\bturn-focus\b'))
            expect(a.locator('#my-player .number-card')).to_have_count(3)
            reveal = a.evaluate('window.uiWire.deals.at(-1)')
            assert reveal['value'].isdigit() and float(reveal['opacity']) == 1, reveal
            assert all(t['duration'] <= 120 and t['delay'] == 0 for t in reveal['animations']), reveal
            report['draw_first_frame'] = reveal
            assert a.evaluate("getComputedStyle(document.querySelector('#my-player .number-cards'),'::after').content") in ['none','normal']
            print(f'PASS: three rapid confirmed discards in {rapid[-1]:.1f}ms; no duplicate submission; draw fully visible on first receipt', flush=True)

            # A restored table must not replay deals/sounds. Saved opt-in still
            # requires a trusted input before an audio engine is created.
            a.reload()
            expect(a.locator('#my-player .number-card')).to_have_count(3)
            expect(a.locator('#sound-toggle')).to_have_attribute('aria-pressed', 'true')
            assert a.evaluate('window.uiWire.snapshots.at(-1)') == 0
            assert a.evaluate('window.uiAudio.contexts') == 0
            a.emulate_media(reduced_motion='reduce')
            assert a.evaluate("document.querySelectorAll('.number-card').length") == 5
            b.locator('#hit').click()
            expect(a.locator('#opponent .number-card')).to_have_count(3)
            expect(a.locator('#my-player')).to_have_class(re.compile(r'\bturn-focus\b'))
            expect(a.locator('#my-player .player-name')).to_have_text('轮到你')
            assert a.evaluate("[...document.querySelectorAll('.number-card')].every(n => !n.getAnimations().length)")
            # Muting stops currently playing sources as well as future sounds.
            a.locator('#sound-toggle').click()
            wait_for_probe(a, '() => window.uiAudio.active === 0')
            played = a.evaluate('window.uiAudio.started')
            a.locator('#stay').click()
            expect(b.locator('#stay')).to_be_enabled()
            assert a.evaluate('window.uiAudio.started') == played
            a.emulate_media(reduced_motion='no-preference')
            a.locator('#sound-toggle').click()
            wait_for_probe(a, '() => window.uiAudio.started > 0')
            report['presentation'] = {'opt_in': True, 'saved_preference': True, 'snapshot_replay': False,
                                      'reduced_motion': True, 'mute_stops_audio': True}

            a.locator('#journal-open').click()
            expect(a.locator('#journal-dialog')).to_be_visible()
            expect(a.locator('#events li')).not_to_have_count(0)
            a.locator('#journal-close').click()
            # Mute in the same received-result task, while all three verdict
            # notes are scheduled. This verifies immediate stop, not just quiet
            # after their natural duration. The actual match still ends normally.
            a.evaluate('window.uiMuteOnResult = true')
            a.locator('#table-menu-open').click()
            a.locator('#surrender').click()
            a.locator('#confirm-ok').click()
            expect(a.locator('#rematch')).to_be_visible()
            expect(a.locator('#turn-hint')).to_contain_text('本场结束')
            expect(a.locator('#my-player')).not_to_have_class(re.compile(r'\bturn-focus\b'))
            expect(a.locator('#stay')).to_be_disabled()
            expect(a.locator('#sound-toggle')).to_have_attribute('aria-pressed', 'false')
            assert a.evaluate('window.uiAudio.cutOff') >= 3
            wait_for_probe(a, '() => window.uiAudio.active === 0')
            a.locator('#rematch').click()
            wait_for_probe(b, '() => window.uiWire.rematches[1] === true')
            b.locator('#rematch').click()
            expect(a.locator('#rematch')).to_be_hidden()
            expect(a.locator('#game')).to_be_visible()
            # Check the ending controls with a freshly replenished full hand.
            a.locator('#table-menu-open').click()
            a.locator('#surrender').click(); a.locator('#confirm-ok').click()
            expect(a.locator('#rematch')).to_be_visible()
            for width, height in [(1920, 1080), (1440, 900), (1366, 768), (390, 844), (360, 640), (320, 568), (844, 390)]:
                a.set_viewport_size({'width': width, 'height': height})
                a.wait_for_timeout(80)
                result = a.evaluate("""() => {
                  const table=document.getElementById('play-drop').getBoundingClientRect();
                  const button=document.getElementById('rematch').getBoundingClientRect();
                  return {top:button.top,bottom:button.bottom,tableTop:0,tableBottom:innerHeight};
                }""")
                assert result['top'] >= result['tableTop'] and result['bottom'] <= result['tableBottom'], (width,height,result)
            report['timed_mobile'] = check_timed_mobile(browser, url, config, seat_key, OUT)
            assert not errors, errors
            (OUT / 'web-ui-report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
            print('PASS: nine viewports, six timed mobile sizes with eight number cards, native fullscreen, mouse/touch gestures, pagination, recovery, journal and rematch; zero browser errors')
        finally:
            for index, page in enumerate(browser.contexts):
                for tab in page.pages:
                    if not tab.is_closed():
                        tab.screenshot(path=str(OUT / f'web-ui-final-{index}.png'), animations='disabled')
            browser.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--base-path', default='/re7')
    parser.add_argument('--url')
    parser.add_argument('--network', action='store_true', help='Include measured RTT for a remote server or SSH tunnel; retain the local UI budget')
    args = parser.parse_args()
    OUT.mkdir(exist_ok=True)
    if args.url:
        check_usability(args.url.rstrip('/'), short_auth=False, network=args.network)
        return
    # Retain diagnostics. On Windows another process can briefly retain a log
    # handle after server exit, making deletion with a temporary folder fail.
    log_path = OUT / 'web-ui-server.log'
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    env = dict(os.environ, NOIR_ORIGIN='', NOIR_BASE_PATH=args.base_path)
    with log_path.open('w', encoding='utf-8') as log:
        script = f"import importlib,uvicorn; module=importlib.import_module('web.app'); module.AUTH_TIMEOUT=.5; uvicorn.run(module.app,host='127.0.0.1',port={port})"
        process = subprocess.Popen([sys.executable, '-c', script], cwd=ROOT, env=env, stdout=log, stderr=log)
        try:
            url = f'http://127.0.0.1:{port}' + args.base_path.rstrip('/')
            for _ in range(100):
                try:
                    urllib.request.urlopen(url + '/healthz', timeout=.5).close()
                    break
                except OSError:
                    if process.poll() is not None:
                        raise RuntimeError(log_path.read_text(encoding='utf-8'))
                    time.sleep(.1)
            else:
                raise RuntimeError('The UI acceptance server did not start')
            check_usability(url)
        finally:
            process.terminate()
            process.wait(timeout=10)


if __name__ == '__main__':
    main()
