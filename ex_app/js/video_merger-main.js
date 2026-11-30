/* Video Merger — frontend (vanilla JS, no build step). Mounted by AppAPI into <div id="content">. */
(function () {
	'use strict'

	const APP_ID = 'video_merger'
	const OCg = window.OC || {}
	const BASE = OCg.generateUrl ? OCg.generateUrl('/apps/app_api/proxy/' + APP_ID) : '/index.php/apps/app_api/proxy/' + APP_ID

	// ------------------------------------------------------------------ helpers
	const $ = (sel, root = document) => root.querySelector(sel)
	const h = (tag, attrs = {}, ...children) => {
		const el = document.createElement(tag)
		for (const [k, v] of Object.entries(attrs || {})) {
			if (v === undefined || v === null || v === false) continue
			if (k === 'class') el.className = v
			else if (k.startsWith('on')) el.addEventListener(k.slice(2), v)
			else if (k === 'html') el.innerHTML = v
			else el.setAttribute(k, v === true ? '' : v)
		}
		for (const c of children.flat()) {
			if (c === null || c === undefined || c === false) continue
			el.append(c instanceof Node ? c : document.createTextNode(String(c)))
		}
		return el
	}
	const token = () => (OCg.requestToken || (document.head.dataset && document.head.dataset.requesttoken) || '')

	async function api(method, path, body) {
		const res = await fetch(BASE + path, {
			method,
			credentials: 'same-origin',
			headers: { requesttoken: token(), 'Content-Type': 'application/json', Accept: 'application/json' },
			body: body ? JSON.stringify(body) : undefined,
		})
		let data = null
		try { data = await res.json() } catch (e) { /* empty */ }
		if (!res.ok) throw new Error((data && (data.detail || data.message)) || ('HTTP ' + res.status))
		return data
	}

	const fmtDur = (s) => {
		if (!s && s !== 0) return '—'
		s = Math.round(s)
		const hh = Math.floor(s / 3600), mm = Math.floor((s % 3600) / 60), ss = s % 60
		return (hh ? hh + ':' + String(mm).padStart(2, '0') : mm) + ':' + String(ss).padStart(2, '0')
	}
	const fmtSize = (b) => {
		if (!b) return '—'
		const u = ['B', 'KB', 'MB', 'GB', 'TB']; let i = 0
		while (b >= 1024 && i < u.length - 1) { b /= 1024; i++ }
		return b.toFixed(i > 1 ? 1 : 0) + ' ' + u[i]
	}
	const parseDate = (v) => {
		if (!v) return null
		const t = Date.parse(String(v).replace(/^(\d{4}):(\d{2}):(\d{2})/, '$1-$2-$3'))
		return isNaN(t) ? null : t
	}
	const fmtDate = (ms) => ms ? new Date(ms).toLocaleString('pl-PL', { dateStyle: 'short', timeStyle: 'short' }) : '—'
	const collator = new Intl.Collator('pl', { numeric: true, sensitivity: 'base' })
	const basename = (p) => p.split('/').filter(Boolean).pop() || '/'
	const store = {
		get(k, d) { try { const v = localStorage.getItem('vm_' + k); return v ? JSON.parse(v) : d } catch (e) { return d } },
		set(k, v) { try { localStorage.setItem('vm_' + k, JSON.stringify(v)) } catch (e) { /* ignore */ } },
	}

	// ------------------------------------------------------------------ state
	const S = {
		server: null,
		folder: '/',
		recursive: false,
		videos: [], // {path,name,size,mtime,fileid,etag,info,selected}
		sortKey: 'name',
		sortDir: 1,
		check: null,
		jobs: [],
		pollTimer: null,
		settings: {
			mode: 'auto', codec: 'h264', hw: 'cpu', resolution: 'source', custom_width: 1920, custom_height: 1080,
			orientation: 'auto', fit: 'pad', fps: 'source', rate_control: 'crf', crf: '', bitrate_kbps: 8000,
			preset: 'medium', container: 'mp4', audio: 'aac', audio_bitrate_kbps: 192, fade: 0,
		},
		outputFolder: null,
		outputName: '',
		outputNameTouched: false,
	}

	// ------------------------------------------------------------------ styles
	const CSS = `
	#vm { padding: 16px 20px 80px; max-width: 1400px; margin: 0 auto; box-sizing: border-box; }
	#vm * { box-sizing: border-box; }
	#vm h2 { font-size: 22px; font-weight: 700; margin: 4px 0 14px; display:flex; align-items:center; gap:10px }
	#vm h3 { font-size: 16px; font-weight: 700; margin: 0 0 10px }
	#vm .vm-grid { display: grid; grid-template-columns: minmax(0, 1fr) 400px; gap: 16px; align-items: start }
	@media (max-width: 1000px) { #vm .vm-grid { grid-template-columns: 1fr } }
	#vm .vm-card { background: var(--color-main-background); border: 1px solid var(--color-border); border-radius: var(--border-radius-large, 10px); padding: 14px }
	#vm .vm-row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap }
	#vm .vm-row + .vm-row { margin-top: 8px }
	#vm input[type=text], #vm input[type=number], #vm select { margin: 0; min-height: 36px }
	#vm .vm-path { flex: 1 1 260px; min-width: 0 }
	#vm button { margin: 0; min-height: 36px }
	#vm button.primary { background: var(--color-primary-element); color: var(--color-primary-element-text); border-color: var(--color-primary-element) }
	#vm .vm-muted { color: var(--color-text-maxcontrast); font-size: 13px }
	#vm .vm-list { margin-top: 12px; border-top: 1px solid var(--color-border) }
	#vm .vm-item { display: grid; grid-template-columns: 22px 28px 96px minmax(0, 1fr) auto; gap: 10px; align-items: center; padding: 8px 4px; border-bottom: 1px solid var(--color-border); }
	#vm .vm-item.off { opacity: .45 }
	#vm .vm-item.drag-over { border-top: 3px solid var(--color-primary-element) }
	#vm .vm-item .num { font-weight: 700; text-align: center; color: var(--color-text-maxcontrast) }
	#vm .vm-handle { cursor: grab; text-align: center; user-select: none; font-size: 18px; color: var(--color-text-maxcontrast) }
	#vm .vm-thumb { width: 96px; height: 54px; border-radius: 6px; background: var(--color-background-dark) center/cover no-repeat; cursor: pointer; position: relative }
	#vm .vm-thumb span { position: absolute; right: 3px; bottom: 3px; background: rgba(0,0,0,.7); color: #fff; font-size: 11px; padding: 0 4px; border-radius: 4px }
	#vm .vm-name { font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap }
	#vm .vm-meta { font-size: 12px; color: var(--color-text-maxcontrast); display: flex; gap: 10px; flex-wrap: wrap }
	#vm .vm-meta b { color: var(--color-main-text); font-weight: 600 }
	#vm .vm-moves { display: flex; gap: 4px }
	#vm .vm-moves button { min-width: 34px; padding: 0 6px }
	@media (max-width: 600px) {
		#vm { padding: 10px 8px 80px }
		#vm .vm-item { grid-template-columns: 22px 72px minmax(0,1fr); }
		#vm .vm-item .num { display:none }
		#vm .vm-thumb { width: 72px; height: 40px }
		#vm .vm-moves { grid-column: 1 / -1; justify-content: flex-end }
		#vm .vm-handle { display: none }
	}
	#vm .vm-badge { display: inline-block; padding: 2px 8px; border-radius: 12px; font-size: 12px; font-weight: 600 }
	#vm .vm-badge.ok { background: var(--color-success, #2d7b41); color: #fff }
	#vm .vm-badge.warn { background: var(--color-warning, #a37200); color: #fff }
	#vm .vm-badge.err { background: var(--color-error, #c9302c); color: #fff }
	#vm .vm-field { display: grid; grid-template-columns: 105px minmax(0, 1fr); gap: 8px; align-items: center; margin-bottom: 8px }
	#vm .vm-field label { font-size: 13px; font-weight: 600 }
	#vm .vm-field select, #vm .vm-field input { width: 100% }
	#vm .vm-hint { font-size: 12px; color: var(--color-text-maxcontrast); margin: -4px 0 10px 113px }
	#vm details summary { cursor: pointer; font-weight: 600; margin: 6px 0 10px }
	#vm .vm-sumbar { position: sticky; bottom: 0; background: var(--color-main-background); border-top: 1px solid var(--color-border); padding: 12px 0 4px; margin-top: 12px }
	#vm .vm-job { padding: 10px 0; border-bottom: 1px solid var(--color-border) }
	#vm .vm-job:last-child { border-bottom: 0 }
	#vm .vm-bar { height: 8px; background: var(--color-background-dark); border-radius: 4px; overflow: hidden; margin: 6px 0 }
	#vm .vm-bar > div { height: 100%; background: var(--color-primary-element); transition: width .4s }
	#vm .vm-empty { padding: 30px; text-align: center; color: var(--color-text-maxcontrast) }
	.vm-modal-bg { position: fixed; inset: 0; background: rgba(0,0,0,.5); z-index: 10000; display: flex; align-items: center; justify-content: center; padding: 12px }
	.vm-modal { background: var(--color-main-background); color: var(--color-main-text); border-radius: 12px; padding: 16px; width: min(560px, 100%); max-height: 85vh; display: flex; flex-direction: column; gap: 10px }
	.vm-modal.wide { width: min(1000px, 100%) }
	.vm-modal .vm-flist { overflow: auto; border: 1px solid var(--color-border); border-radius: 8px; min-height: 200px }
	.vm-modal .vm-flist div { padding: 9px 12px; cursor: pointer; border-bottom: 1px solid var(--color-border) }
	.vm-modal .vm-flist div:hover { background: var(--color-background-hover) }
	.vm-modal video { width: 100%; max-height: 70vh; background: #000; border-radius: 8px }
	.vm-crumbs { display:flex; flex-wrap:wrap; gap:4px; font-size: 13px }
	.vm-crumbs a { cursor:pointer; color: var(--color-primary-element); }
	`

	// ------------------------------------------------------------------ settings options
	const OPT = {
		mode: [['auto', 'Automatycznie (bez przekodowania, jeśli się da)'], ['copy', 'Tylko łączenie bez przekodowania'], ['reencode', 'Zawsze przekoduj']],
		resolution: [['source', 'Jak pierwszy klip'], ['largest', 'Największa z klipów'], ['2160p', '4K (2160p)'], ['1440p', '1440p'], ['1080p', 'Full HD (1080p)'], ['720p', 'HD (720p)'], ['480p', '480p'], ['custom', 'Własna…']],
		orientation: [['auto', 'Jak pierwszy klip'], ['landscape', 'Pozioma'], ['portrait', 'Pionowa']],
		fit: [['pad', 'Czarne pasy'], ['blur', 'Rozmyte tło'], ['crop', 'Przytnij do kadru'], ['stretch', 'Rozciągnij']],
		fps: [['source', 'Jak pierwszy klip'], ['24', '24'], ['25', '25'], ['30', '30'], ['50', '50'], ['60', '60']],
		preset: [['fast', 'Szybko'], ['medium', 'Zrównoważony'], ['slow', 'Wolno (mniejszy plik)']],
		rate_control: [['crf', 'Stała jakość (CRF/QP)'], ['bitrate', 'Bitrate']],
		hw: [['cpu', 'CPU'], ['vaapi', 'VAAPI (Intel/AMD GPU)'], ['nvenc', 'NVENC (NVIDIA)']],
		audio: [['aac', 'AAC'], ['opus', 'Opus'], ['none', 'Bez dźwięku']],
		container: [['mp4', 'MP4'], ['mkv', 'MKV'], ['mov', 'MOV'], ['webm', 'WebM']],
	}

	// ------------------------------------------------------------------ rendering
	let root
	function mount() {
		const content = document.getElementById('content') || document.body
		content.innerHTML = ''
		if (!document.getElementById('vm-style')) document.head.append(h('style', { id: 'vm-style' }, CSS))
		root = h('div', { id: 'vm' })
		content.append(root)
		root.append(
			h('h2', {}, '🎬 Video Merger'),
			h('div', { class: 'vm-grid' },
				h('div', {},
					h('div', { class: 'vm-card', id: 'vm-source' }),
					h('div', { class: 'vm-card', id: 'vm-jobs', style: 'margin-top:16px' }),
				),
				h('div', { class: 'vm-card', id: 'vm-settings' }),
			),
		)
		renderSource()
		renderSettings()
		renderJobs()
	}

	function renderSource() {
		const box = $('#vm-source'); box.innerHTML = ''
		const pathInput = h('input', { type: 'text', class: 'vm-path', value: S.folder, placeholder: '/Filmy/Wakacje', onkeydown: (e) => { if (e.key === 'Enter') { S.folder = e.target.value || '/'; loadVideos() } } })
		box.append(
			h('h3', {}, '1. Źródło'),
			h('div', { class: 'vm-row' },
				pathInput,
				h('button', { onclick: () => openFolderPicker(S.folder, (p) => { S.folder = p; S.outputFolder = null; loadVideos() }) }, '📁 Wybierz'),
				h('button', { class: 'primary', onclick: () => { S.folder = pathInput.value || '/'; loadVideos() } }, 'Wczytaj'),
			),
			h('div', { class: 'vm-row' },
				h('label', {}, h('input', { type: 'checkbox', checked: S.recursive, onchange: (e) => { S.recursive = e.target.checked; loadVideos() } }), ' z podfolderami'),
			),
		)
		if (!S.videos.length) {
			box.append(h('div', { class: 'vm-empty', id: 'vm-listarea' }, S.loading ? 'Wczytywanie…' : (S.loaded ? 'Brak filmów w tym folderze.' : 'Wybierz folder z filmami i kliknij „Wczytaj”.')))
			return
		}
		const sel = S.videos.filter(v => v.selected)
		box.append(
			h('h3', { style: 'margin-top:16px' }, '2. Kolejność i wybór'),
			h('div', { class: 'vm-row' },
				h('label', { class: 'vm-muted' }, 'Sortuj wg'),
				selectEl([['name', 'Nazwy pliku'], ['created', 'Daty nagrania'], ['mtime', 'Daty modyfikacji'], ['duration', 'Długości'], ['size', 'Rozmiaru']], S.sortKey, (v) => { S.sortKey = v; applySort() }),
				h('button', { title: 'Odwróć kierunek', onclick: () => { S.sortDir *= -1; applySort() } }, S.sortDir > 0 ? '↑ rosnąco' : '↓ malejąco'),
				h('span', { style: 'flex:1' }),
				h('button', { onclick: () => { S.videos.forEach(v => { v.selected = true }); onSelectionChanged() } }, 'Zaznacz wszystkie'),
				h('button', { onclick: () => { S.videos.forEach(v => { v.selected = false }); onSelectionChanged() } }, 'Odznacz'),
			),
		)
		const list = h('div', { class: 'vm-list', id: 'vm-listarea' })
		let n = 0
		S.videos.forEach((v, idx) => list.append(renderItem(v, idx, v.selected ? ++n : null)))
		box.append(list)

		const total = sel.reduce((a, v) => a + ((v.info && v.info.duration) || 0), 0)
		const size = sel.reduce((a, v) => a + (v.size || 0), 0)
		const probing = S.videos.some(v => !v.info)
		let badge = null
		if (sel.length > 1 && S.check) {
			badge = S.check.copy_possible
				? h('span', { class: 'vm-badge ok', title: S.check.reason }, '⚡ Można połączyć bez przekodowania')
				: h('span', { class: 'vm-badge warn', title: S.check.reason }, '⚙ Wymaga przekodowania: ' + S.check.reason)
		}
		box.append(h('div', { class: 'vm-sumbar' },
			h('div', { class: 'vm-row' },
				h('span', {}, h('b', {}, String(sel.length)), ' z ', String(S.videos.length), ' klipów · ', h('b', {}, fmtDur(total)), ' · ', fmtSize(size)),
				probing ? h('span', { class: 'vm-muted' }, '(analizuję pliki…)') : null,
			),
			badge ? h('div', { class: 'vm-row' }, badge) : null,
		))
	}

	function renderItem(v, idx, number) {
		const i = v.info || {}
		const vid = i.video || {}
		const created = parseDate(i.created)
		const thumb = h('div', {
			class: 'vm-thumb',
			title: 'Podgląd',
			style: v.fileid ? `background-image:url("${OCg.generateUrl('/core/preview?fileId=' + v.fileid + '&x=192&y=108&a=1')}")` : '',
			onclick: () => openPlayer(v),
		}, i.duration ? h('span', {}, fmtDur(i.duration)) : null)
		const row = h('div', { class: 'vm-item' + (v.selected ? '' : ' off'), draggable: 'true', 'data-idx': idx },
			h('input', { type: 'checkbox', checked: v.selected, onchange: (e) => { v.selected = e.target.checked; onSelectionChanged() } }),
			h('div', { class: 'vm-handle', title: 'Przeciągnij, aby zmienić kolejność' }, number ? h('span', { class: 'num' }, number) : '⋮⋮'),
			thumb,
			h('div', { style: 'min-width:0' },
				h('div', { class: 'vm-name', title: v.path }, v.name),
				h('div', { class: 'vm-meta' },
					i.error ? h('span', { style: 'color:var(--color-error)' }, '⚠ ' + i.error) : null,
					vid.codec ? h('span', {}, h('b', {}, vid.display_width + '×' + vid.display_height), ' ', (vid.fps ? vid.fps + ' fps' : '')) : null,
					vid.codec ? h('span', {}, vid.codec.toUpperCase() + (i.audio ? ' + ' + i.audio.codec : ' · bez dźwięku')) : null,
					h('span', { title: 'Data nagrania' }, '📅 ', fmtDate(created || v.mtime * 1000)),
					h('span', {}, fmtSize(v.size)),
					S.recursive ? h('span', {}, '📁 ' + v.path.split('/').slice(0, -1).join('/')) : null,
				),
			),
			h('div', { class: 'vm-moves' },
				h('button', { title: 'Na początek', onclick: () => move(idx, 0) }, '⤒'),
				h('button', { title: 'W górę', onclick: () => move(idx, idx - 1) }, '↑'),
				h('button', { title: 'W dół', onclick: () => move(idx, idx + 1) }, '↓'),
			),
		)
		row.addEventListener('dragstart', (e) => { e.dataTransfer.setData('text/plain', String(idx)); e.dataTransfer.effectAllowed = 'move' })
		row.addEventListener('dragover', (e) => { e.preventDefault(); row.classList.add('drag-over') })
		row.addEventListener('dragleave', () => row.classList.remove('drag-over'))
		row.addEventListener('drop', (e) => {
			e.preventDefault(); row.classList.remove('drag-over')
			const from = parseInt(e.dataTransfer.getData('text/plain'), 10)
			if (!isNaN(from)) move(from, from < idx ? idx - 1 : idx)
		})
		return row
	}

	function selectEl(options, value, onChange, attrs = {}) {
		const s = h('select', { ...attrs, onchange: (e) => onChange(e.target.value) },
			options.map(([v, label, disabled]) => h('option', { value: v, selected: String(v) === String(value), disabled: !!disabled }, label)))
		return s
	}

	function field(label, control, hint) {
		return [h('div', { class: 'vm-field' }, h('label', {}, label), control), hint ? h('div', { class: 'vm-hint' }, hint) : null].filter(Boolean)
	}

	function renderSettings() {
		const box = $('#vm-settings'); box.innerHTML = ''
		const st = S.settings
		const enc = (S.server && S.server.encoders) || { video: {}, audio: {}, hw: {} }
		const containers = (S.server && S.server.containers) || {}
		const cont = containers[st.container] || { video: ['h264', 'hevc', 'av1', 'vp9'], audio: ['aac', 'opus'] }
		const set = (k) => (v) => { st[k] = v; normalizeSettings(); renderSettings(); if (k === 'container') { refreshOutputName(); runCheck() } }
		const reencode = st.mode !== 'copy'

		box.append(h('h3', {}, '3. Ustawienia wyjścia'))
		box.append(...field('Tryb', selectEl(OPT.mode, st.mode, set('mode'))))
		box.append(...field('Kontener', selectEl(OPT.container, st.container, set('container'))))

		if (reencode) {
			const codecOpts = Object.entries((S.server && S.server.codecs) || { h264: 'H.264', hevc: 'H.265', av1: 'AV1', vp9: 'VP9' })
				.map(([k, label]) => {
					const avail = enc.video && enc.video[k] && Object.values(enc.video[k]).some(Boolean)
					return [k, label + (cont.video.includes(k) ? '' : ' (nie w ' + st.container + ')') + (avail ? '' : ' — niedostępny'), !cont.video.includes(k) || !avail]
				})
			box.append(...field('Kodek', selectEl(codecOpts, st.codec, set('codec'))))
			const hwOpts = OPT.hw.map(([k, label]) => [k, label + ((enc.video[st.codec] || {})[k] ? '' : ' — niedostępne'), !(enc.video[st.codec] || {})[k]])
			box.append(...field('Akceleracja', selectEl(hwOpts, st.hw, set('hw'))))
			box.append(...field('Rozdzielczość', selectEl(OPT.resolution, st.resolution, set('resolution'))))
			if (st.resolution === 'custom') {
				box.append(...field('Wymiary', h('div', { class: 'vm-row', style: 'flex-wrap:nowrap' },
					h('input', { type: 'number', min: 16, max: 8192, step: 2, value: st.custom_width, onchange: (e) => { st.custom_width = +e.target.value } }),
					'×',
					h('input', { type: 'number', min: 16, max: 8192, step: 2, value: st.custom_height, onchange: (e) => { st.custom_height = +e.target.value } }),
				)))
			} else {
				box.append(...field('Orientacja', selectEl(OPT.orientation, st.orientation, set('orientation'))))
			}
			box.append(...field('Dopasowanie', selectEl(OPT.fit, st.fit, set('fit')), 'Jak traktować klipy o innych proporcjach (np. pionowe z telefonu).'))
			box.append(...field('FPS', selectEl(OPT.fps, st.fps, set('fps'))))
			box.append(...field('Szybkość', selectEl(OPT.preset, st.preset, set('preset'))))

			const adv = h('details', { open: store.get('adv_open', false) || undefined, ontoggle: (e) => store.set('adv_open', e.target.open) }, h('summary', {}, 'Zaawansowane'))
			adv.append(...field('Jakość', selectEl(OPT.rate_control, st.rate_control, set('rate_control'))))
			if (st.rate_control === 'crf') {
				const def = ((S.server && S.server.default_crf) || {})[st.codec]
				adv.append(...field(st.hw === 'cpu' ? 'CRF' : 'QP/CQ', h('input', { type: 'number', min: 0, max: 63, placeholder: 'domyślnie ' + (def ?? ''), value: st.crf, onchange: (e) => { st.crf = e.target.value } }),
					'Mniej = lepsza jakość i większy plik. Domyślnie ' + (def ?? '') + '.'))
			} else {
				adv.append(...field('Bitrate (kb/s)', h('input', { type: 'number', min: 100, max: 200000, step: 100, value: st.bitrate_kbps, onchange: (e) => { st.bitrate_kbps = +e.target.value } })))
			}
			const audioOpts = OPT.audio.map(([k, label]) => [k, label, k !== 'none' && (!cont.audio.includes(k) || !(enc.audio || {})[k])])
			adv.append(...field('Dźwięk', selectEl(audioOpts, st.audio, set('audio'))))
			if (st.audio !== 'none') {
				adv.append(...field('Bitrate audio', selectEl([[96, '96 kb/s'], [128, '128 kb/s'], [160, '160 kb/s'], [192, '192 kb/s'], [256, '256 kb/s'], [320, '320 kb/s']], st.audio_bitrate_kbps, (v) => { st.audio_bitrate_kbps = +v })))
			}
			adv.append(...field('Fade in/out', selectEl([[0, 'Brak'], [0.5, '0,5 s'], [1, '1 s'], [2, '2 s'], [3, '3 s']], st.fade, (v) => { st.fade = +v }), 'Płynne wejście i wyjście na początku i końcu filmu.'))
			box.append(adv)
		} else {
			box.append(h('div', { class: 'vm-hint', style: 'margin-left:0' }, 'Klipy zostaną sklejone bez przekodowania. Działa tylko, gdy wszystkie mają identyczne parametry (kodek, rozdzielczość, FPS, dźwięk) — np. nagrania z tego samego aparatu.'))
		}

		box.append(h('h3', { style: 'margin-top:16px' }, '4. Plik wynikowy'))
		const outFolder = S.outputFolder || S.folder
		box.append(...field('Folder', h('div', { class: 'vm-row', style: 'flex-wrap:nowrap' },
			h('input', { type: 'text', value: outFolder, readonly: true, style: 'flex:1;min-width:0' }),
			h('button', { onclick: () => openFolderPicker(outFolder, (p) => { S.outputFolder = p; renderSettings() }) }, '📁'),
		)))
		box.append(...field('Nazwa', h('input', { type: 'text', value: S.outputName, oninput: (e) => { S.outputName = e.target.value; S.outputNameTouched = true } })))

		const sel = S.videos.filter(v => v.selected)
		box.append(h('div', { class: 'vm-row', style: 'margin-top:12px' },
			h('button', { class: 'primary', style: 'width:100%', disabled: sel.length < 1 || undefined, onclick: submitJob },
				sel.length ? `▶ Renderuj (${sel.length} ${sel.length === 1 ? 'klip' : 'klipów'})` : 'Wybierz klipy'),
		))
	}

	function normalizeSettings() {
		const st = S.settings
		const enc = (S.server && S.server.encoders) || null
		const conts = (S.server && S.server.containers) || null
		if (!enc || !conts) return
		const cont = conts[st.container]
		const codecOk = (c) => cont.video.includes(c) && Object.values(enc.video[c] || {}).some(Boolean)
		if (!codecOk(st.codec)) st.codec = ['h264', 'hevc', 'vp9', 'av1'].find(codecOk) || st.codec
		const hwMap = enc.video[st.codec] || {}
		if (!hwMap[st.hw]) st.hw = Object.keys(hwMap).find(k => hwMap[k]) || 'cpu'
		if (st.audio !== 'none' && !cont.audio.includes(st.audio)) st.audio = cont.audio[0]
	}

	function renderJobs() {
		const box = $('#vm-jobs'); box.innerHTML = ''
		box.append(h('h3', {}, 'Zadania'))
		if (!S.jobs.length) { box.append(h('div', { class: 'vm-muted' }, 'Brak zadań. Wyniki pojawią się też w powiadomieniach Nextclouda.')); return }
		const labels = { queued: 'W kolejce', downloading: 'Pobieranie', rendering: 'Renderowanie', uploading: 'Wysyłanie', done: 'Gotowe', error: 'Błąd', cancelled: 'Anulowano' }
		for (const j of S.jobs) {
			const active = !['done', 'error', 'cancelled'].includes(j.status)
			const cls = j.status === 'done' ? 'ok' : (j.status === 'error' ? 'err' : (active ? 'warn' : ''))
			const name = basename(j.result_path || j.output_path)
			const eta = active && j.meta && j.meta.eta_s ? ' · zostało ~' + fmtDur(j.meta.eta_s) + (j.meta.speed ? ' · ' + j.meta.speed + '×' : '') : ''
			box.append(h('div', { class: 'vm-job' },
				h('div', { class: 'vm-row' },
					h('span', { class: 'vm-badge ' + cls }, labels[j.status] || j.status),
					h('b', { style: 'flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap' }, name),
					j.status === 'done' ? h('a', { class: 'button', href: OCg.generateUrl('/apps/files/?dir=' + encodeURIComponent(j.result_path.split('/').slice(0, -1).join('/') || '/') + '&openfile=true&scrollto=' + encodeURIComponent(name)) }, 'Otwórz') : null,
					h('button', { onclick: () => cancelJob(j) }, active ? 'Anuluj' : '✕'),
				),
				active ? h('div', { class: 'vm-bar' }, h('div', { style: `width:${j.progress || 0}%` })) : null,
				h('div', { class: 'vm-muted' },
					`${j.files.length} klipów · ${fmtDate(j.created * 1000)}`,
					j.mode_used ? (j.mode_used === 'copy' ? ' · bez przekodowania' : ` · ${j.meta.width}×${j.meta.height} ${j.meta.encoder}`) : '',
					j.result_size ? ' · ' + fmtSize(j.result_size) : '',
					active ? ` · ${Math.round(j.progress || 0)}%` + eta : '',
					j.queue_position ? ` · pozycja w kolejce: ${j.queue_position}` : '',
				),
				j.message ? h('div', { class: 'vm-muted', style: j.status === 'error' ? 'color:var(--color-error)' : '' }, j.message) : null,
			))
		}
	}

	// ------------------------------------------------------------------ actions
	function move(from, to) {
		if (to < 0 || to >= S.videos.length || from === to) return
		const [it] = S.videos.splice(from, 1)
		S.videos.splice(to, 0, it)
		onSelectionChanged()
	}

	function sortValue(v, key) {
		switch (key) {
		case 'created': return parseDate(v.info && v.info.created) || v.mtime * 1000
		case 'mtime': return v.mtime
		case 'duration': return (v.info && v.info.duration) || 0
		case 'size': return v.size || 0
		default: return null
		}
	}

	function applySort() {
		const k = S.sortKey, d = S.sortDir
		S.videos.sort((a, b) => {
			if (k === 'name') return d * collator.compare(a.recPath || a.name, b.recPath || b.name)
			const r = (sortValue(a, k) - sortValue(b, k)) || collator.compare(a.name, b.name)
			return d * r
		})
		store.set('sort', { key: S.sortKey, dir: S.sortDir })
		onSelectionChanged()
	}

	function refreshOutputName() {
		if (S.outputNameTouched && S.outputName) {
			S.outputName = S.outputName.replace(/\.(mp4|mkv|mov|webm)$/i, '') + '.' + S.settings.container
			return
		}
		const base = S.folder === '/' ? 'polaczone' : basename(S.folder)
		S.outputName = `${base} - połączone.${S.settings.container}`
	}

	let checkTimer = null
	function runCheck() {
		clearTimeout(checkTimer)
		checkTimer = setTimeout(async () => {
			const sel = S.videos.filter(v => v.selected)
			if (sel.length < 2 || sel.some(v => !v.info || v.info.error)) { S.check = null; renderSource(); return }
			try { S.check = await api('POST', '/api/check', { infos: sel.map(v => v.info), container: S.settings.container }) } catch (e) { S.check = null }
			renderSource()
		}, 250)
	}

	function onSelectionChanged() {
		renderSource()
		renderSettings()
		runCheck()
	}

	async function loadVideos(preselect) {
		S.loading = true; S.loaded = false; S.videos = []; S.check = null
		store.set('folder', S.folder)
		renderSource()
		try {
			const data = await api('GET', '/api/videos?path=' + encodeURIComponent(S.folder) + '&recursive=' + (S.recursive ? 'true' : 'false'))
			S.folder = data.path
			const pre = preselect ? new Set(preselect) : null
			S.videos = data.videos.map(v => ({ ...v, recPath: S.recursive ? v.path : null, selected: pre ? pre.has(v.path) : !/ - połączone( \(\d+\))?\.\w+$/.test(v.name) }))
			if (!S.outputNameTouched) refreshOutputName()
		} catch (e) {
			showError('Nie udało się wczytać folderu: ' + e.message)
		}
		S.loading = false; S.loaded = true
		applySort()
		probeMissing()
	}

	async function probeMissing() {
		const todo = S.videos.filter(v => !v.info)
		for (let i = 0; i < todo.length; i += 8) {
			const chunk = todo.slice(i, i + 8)
			try {
				const res = await api('POST', '/api/probe', { files: chunk.map(v => ({ path: v.path, etag: v.etag })) })
				for (const v of chunk) v.info = res[v.path] || { error: 'brak danych' }
			} catch (e) {
				for (const v of chunk) v.info = { error: e.message }
			}
			if (S.sortKey === 'created' || S.sortKey === 'duration') applySort()
			else onSelectionChanged()
		}
	}

	async function submitJob() {
		const sel = S.videos.filter(v => v.selected)
		if (!sel.length) return
		const st = { ...S.settings }
		if (st.crf === '' || st.crf === null) delete st.crf
		try {
			await api('POST', '/api/jobs', {
				files: sel.map(v => v.path),
				output_folder: S.outputFolder || S.folder,
				output_name: S.outputName || 'polaczone.' + st.container,
				settings: st,
			})
			toast('Dodano zadanie renderowania')
			await pollJobs()
			$('#vm-jobs').scrollIntoView({ behavior: 'smooth', block: 'start' })
		} catch (e) {
			showError(e.message)
		}
	}

	async function cancelJob(j) {
		try { await api('DELETE', '/api/jobs/' + j.id) } catch (e) { showError(e.message) }
		pollJobs()
	}

	async function pollJobs() {
		clearTimeout(S.pollTimer)
		try {
			const data = await api('GET', '/api/jobs')
			S.jobs = data.jobs
			renderJobs()
		} catch (e) { /* keep last */ }
		const active = S.jobs.some(j => !['done', 'error', 'cancelled'].includes(j.status))
		S.pollTimer = setTimeout(pollJobs, active ? 1500 : 15000)
	}

	// ------------------------------------------------------------------ modals
	function modal(content, wide) {
		const bg = h('div', { class: 'vm-modal-bg', onclick: (e) => { if (e.target === bg) close() } })
		const box = h('div', { class: 'vm-modal' + (wide ? ' wide' : '') })
		const close = () => { bg.remove(); document.removeEventListener('keydown', esc) }
		const esc = (e) => { if (e.key === 'Escape') close() }
		document.addEventListener('keydown', esc)
		content(box, close)
		bg.append(box)
		document.body.append(bg)
		return close
	}

	function openFolderPicker(start, onPick) {
		modal((box, close) => {
			let cur = start || '/'
			const crumbs = h('div', { class: 'vm-crumbs' })
			const list = h('div', { class: 'vm-flist' })
			const load = async (p) => {
				list.innerHTML = '<div class="vm-muted">Wczytywanie…</div>'
				try {
					const data = await api('GET', '/api/folders?path=' + encodeURIComponent(p))
					cur = data.path
					crumbs.innerHTML = ''
					const parts = cur.split('/').filter(Boolean)
					crumbs.append(h('a', { onclick: () => load('/') }, '🏠'))
					parts.forEach((part, i) => crumbs.append(' / ', h('a', { onclick: () => load('/' + parts.slice(0, i + 1).join('/')) }, part)))
					list.innerHTML = ''
					if (cur !== '/') list.append(h('div', { onclick: () => load(cur.split('/').slice(0, -1).join('/') || '/') }, '⬆ ..'))
					data.folders.forEach(f => list.append(h('div', { onclick: () => load((cur === '/' ? '' : cur) + '/' + f) }, '📁 ' + f)))
					if (!data.folders.length) list.append(h('div', { class: 'vm-muted', style: 'cursor:default' }, 'Brak podfolderów'))
				} catch (e) {
					if (p !== '/') return load('/')
					list.innerHTML = ''; list.append(h('div', {}, 'Błąd: ' + e.message))
				}
			}
			box.append(h('h3', {}, 'Wybierz folder'), crumbs, list,
				h('div', { class: 'vm-row', style: 'justify-content:flex-end' },
					h('button', { onclick: close }, 'Anuluj'),
					h('button', { class: 'primary', onclick: () => { close(); onPick(cur) } }, 'Wybierz ten folder')))
			load(cur)
		})
	}

	function openPlayer(v) {
		const user = (S.server && S.server.user) || (OCg.getCurrentUser && OCg.getCurrentUser().uid) || ''
		const src = (OCg.linkToRemote ? OCg.linkToRemote('dav') : '/remote.php/dav') + '/files/' + encodeURIComponent(user) + v.path.split('/').map(encodeURIComponent).join('/')
		modal((box, close) => {
			box.append(
				h('div', { class: 'vm-row' }, h('b', { style: 'flex:1' }, v.name), h('button', { onclick: close }, '✕')),
				h('video', { src, controls: true, autoplay: true, playsinline: true, preload: 'metadata' }),
			)
		}, true)
	}

	function toast(msg) {
		if (window.OCP && OCP.Toast) OCP.Toast.success(msg)
		else if (OCg.Notification && OCg.Notification.showTemporary) OCg.Notification.showTemporary(msg)
	}
	function showError(msg) {
		if (window.OCP && OCP.Toast) OCP.Toast.error(msg)
		else alert(msg) // eslint-disable-line no-alert
	}

	// ------------------------------------------------------------------ boot
	async function boot() {
		const sort = store.get('sort', null)
		if (sort) { S.sortKey = sort.key; S.sortDir = sort.dir }
		S.folder = store.get('folder', '/')
		mount()
		try {
			S.server = await api('GET', '/api/state')
			if (S.server.settings) Object.assign(S.settings, S.server.settings)
			normalizeSettings()
		} catch (e) {
			showError('Nie można połączyć się z aplikacją: ' + e.message)
		}
		renderSettings()
		pollJobs()

		let preselect = null
		if (new URLSearchParams(location.search).has('fileIds')) {
			try {
				const p = await api('GET', '/api/pending')
				if (p.folder) { S.folder = p.folder; S.outputFolder = null; S.outputNameTouched = false }
				if (p.files && p.files.length) preselect = p.files
			} catch (e) { /* ignore */ }
			try { history.replaceState(null, '', location.pathname) } catch (e) { /* ignore */ }
		}
		if (S.folder && (S.folder !== '/' || preselect)) {
			await loadVideos(preselect)
			if (preselect) {
				// keep the order the user had in Files: selected first, in the given order
				const order = new Map(preselect.map((p, i) => [p, i]))
				S.videos.sort((a, b) => (order.has(a.path) ? order.get(a.path) : 1e9) - (order.has(b.path) ? order.get(b.path) : 1e9))
				onSelectionChanged()
			}
		}
	}

	if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot)
	else boot()
})()
