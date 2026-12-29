(() => {
    'use strict';

    const host = window.chrome.webview;
    const get = id => document.getElementById(id);
    const canvas = get('canvas'), sequence = get('sequence'), panel = get('settings');
    const heading = get('heading'), bar = get('actions'), popup = get('menu');
    let modules = [], specs = {}, actions = [], printerPapers = {};
    const baseKeys = ['原文件名', '原页范围', '页数', '序号'];
    const own = (obj, key) => Object.prototype.hasOwnProperty.call(obj, key);
    const t = key => own(dictionary, key) ? dictionary[key] : key;
    let dictionary = {}, fields = {}, errors = {}, profiles = [], types = [], names, labels, operators, inputModes;
    let data, revision, selected, editingProfile = 0, menuSource, noticeTimer;
    let folded = new Set(), dragged, hoverTarget;
    let files = [], sample = 0, editing = false, trial = null;
    let runner = null;
    let typeAliases = {};
    const cards = new Map();

    function applyLocale(msg) {
        dictionary = msg.i18n || {};
        document.documentElement.lang = msg.lang;
        const theme = msg.theme || {};
        const style = document.documentElement.style;
        document.documentElement.classList.toggle('dark', theme.key === 'night');
        style.fontSize = (14 * (theme.scale || 100) / 100) + 'px';
        for (const [name, color] of Object.entries(theme.colors || {})) {
            if (/^[a-z_]+$/.test(name) && /^#[\da-f]{6}$/i.test(color)) style.setProperty('--' + name, color);
        }
        modules = msg.modules;
        specs = Object.fromEntries(modules.map(m => [m.kind, m]));
        actions = modules.filter(m => m.branch).map(m => m.kind);
        names = Object.fromEntries(modules.map(m => [m.kind, m.title]));
        Object.assign(names,{input:t('输入 PDF'), output:t('保存与完成'),
                             branch:t('分支设置'), other:t('其他情况')});
        labels = {
            '原文件名': t('原文件名'), '原页范围': t('原页范围'), '页数': t('页数'), '序号': t('序号'),
            '类型': t('类型'), '年月': t('年月'), '日期': t('日期'), '交易日期': t('交易日期'),
            '编号': t('编号'), '单位': t('单位'), '金额': t('金额')
        };
        inputModes = {file:t('每个文件一份'), page:t('每页一个文件'), count:t('每几页一个文件'), range:t('按页码范围')};
        operators = {
            eq:t('等于'), neq:t('不等于'), contains:t('包含'), filled:t('不为空'), empty:t('为空'),
            gt:'>', gte:'≥', lt:'<', lte:'≤'
        };
    }

    function send(event, payload = {}) {
        host.postMessage({event, revision, ...payload});
    }

    function label(key) {
        return own(labels, key) ? labels[key] : key;
    }

    function uid() {
        const bytes = crypto.getRandomValues(new Uint8Array(16));
        return Array.from(bytes, n => n.toString(16).padStart(2, '0')).join('');
    }

    function branch(name, type = '') {
        const rule = type ? {key:'类型', op:'eq', value:type} : pageRule();
        return {id:uid(), name, mode:'all', rules:[rule], steps:[]};
    }

    function newStep(kind) {
        const spec = specs[kind];
        const step = {id:uid(), kind, on:true, ...structuredClone(spec.defaults)};
        if (kind==='dedup' && !activeRead())step.keys=['原文件名'];
        if (spec.editor === 'classify') {
            const branches = activeRead() && types.length
                ? types.map(type => branch(type,type)) : [branch(t('未命名'))];
            Object.assign(step, {branches, other:{id:uid(), review:true, steps:[]}});
        }
        return step;
    }

    const pageRule = () => ({key:'页数', op:'gt', value:'1'});
    const group = () => data.steps.find(s => s.kind === 'classify');
    const lanes = () => group() ? [...group().branches, group().other] : [];
    // Only a single, exact type condition is safe to display as a direct link.
    // A branch title is user-editable and is never its matching condition.
    function typeRule(lane) {
        const r = lane?.rules?.length === 1 && lane.rules[0];
        return r && r.key === '类型' && r.op === 'eq' ? r : null;
    }
    const archivePending = () => group()?.on && !group().branches.length &&
        activeRead() && !bound(activeRead()) && !group().other.steps.length && group().other.review;
    const typeName = value => typeof value==='string' && own(typeAliases,value) ? typeAliases[value] : value;
    const typeRoutes = name => (group()?.branches || []).filter(b =>
        typeRule(b) && typeName(typeRule(b).value) === typeName(name));
    function profilesFor(step) {
        const rule = typeRule(locate(step.id)?.scope);
        return rule ? profiles.filter(p => typeName(p.name) === typeName(rule.value)) : profiles;
    }
    function keywords(p, multiple) {
        if (p.keywords?.length) return t('首页关键词') + ' · ' + p.keywords.join(' / ');
        return multiple ? t('缺少首页关键词，需手动核对') : t('所有文件都用这一种');
    }
    function locate(id) {
        if (id === 'input' || id === 'output') return {item:data[id], kind:id};
        for (const lane of lanes()) {
            if (lane.id === id) return lane === group().other ? {item:lane, kind:'other'}
                : {item:lane, kind:'branch', list:group().branches};
        }
        for (const scope of [data, ...lanes()]) {
            const item = scope.steps.find(s => s.id === id);
            if (item) return {item, kind:item.kind, list:scope.steps, scope};
        }
    }

    function available(item) {
        return own(fields, item.id) ? fields[item.id] : baseKeys;
    }

    const paperOnly = () => data?.output.action === 'print';
    const beside = () => !paperOnly() && Boolean(data?.output.beside);
    const locationName = s => s.beside ? t('各自原文件夹') : s.remember ? t('指定文件夹') : t('工作流输出');
    const printActive = () => ['print','both'].includes(data?.output.action);
    const saveOnlyStep = kind => kind === 'compress' || kind === 'folder';
    const skippedStep = kind => paperOnly() && saveOnlyStep(kind) ? t('只打印时跳过') :
        beside() && kind==='folder' ? t('已选择各自原文件夹，跳过此步骤。') : '';
    const compressionModes = () => ({target:t('文件小于'), quality:t('原画质（推荐）· 无损优化'),
        high:t('高质量 · 300 DPI'),balanced:t('均衡 · 200 DPI'),send:t('适合外发 · 150 DPI'),
        small:t('小体积 · 120 DPI'),custom:t('自定义…')});
    const pageScopes = () => ({all:t('全部页'), first:t('首页'), last:t('末页'), range:t('指定页码')});
    const destinationsForFile = () => ({save:t('只保存副本'), print:t('只打印'), both:t('保存并打印')});
    const duplexOptions = () => ({none:t('单面'),long_edge:t('沿长边装订'),short_edge:t('沿短边装订')});
    const layoutsForPrint = () => ({1:t('1 页'),2:t('2 页（左右）'),vertical:t('2 页（上下）'),
        4:t('4 页'),6:t('6 页'),9:t('9 页'),16:t('16 页')});
    function printSummary(p) {
        return [p.copies+' '+t('份'),p.paper,p.layout==='booklet'?t('小册子（对折）'):duplexOptions()[p.duplex],
            p.layout==='normal' && p.nup!=='1' && layoutsForPrint()[p.nup],
            p.combine?t('跨文件连续排版'):t('每份另起一张纸')].filter(Boolean).join(' · ');
    }
    function title(item, kind = item.kind) {
        if (kind==='output') return destinationsForFile()[item.action] || names.output;
        if (kind === 'compress' && item.profile_mode && item.profile_mode !== 'target') return t('压缩 PDF');
        if (kind === 'compress') return item.limit_bytes > 0 ?
            t('每份压到 {p0} MB 以下').replace('{p0}',String(item.limit_bytes / 1000000)) : names.compress;
        if (kind === 'branch') return item.name || names.branch;
        if (kind === 'classify' && (archivePending() || (item.branches.length && item.branches.every(typeRule))))
            return t('按单据类型处理');
        return names[kind];
    }

    const nameFormat = () => t('沿用配置里的命名格式');
    const affixPositions = () => ({prefix:t('加在开头'), suffix:t('加在末尾')});
    // The runner sends only enabled steps. The editor also includes disabled ones.
    const ocrRotates = steps => steps.some(s => s.kind === 'ocr' && s.on !== false && s.rotate && s.scope==='all');
    const rotatesHere = (step, steps) => step.rotate && (step.kind !== 'read' || !ocrRotates(steps));

    function patternText(raw, item, reverse = false) {
        // An imported field may be called "Date" or "Amount". Keep its literal
        // name distinct from a translated preset token in the same template.
        const keys = available(item);
        const display = key => keys.includes(label(key)) ? key : label(key);
        return raw.replace(/\{([^{}]+)\}/g, (_, name) => {
            const key = reverse ? keys.find(k => display(k) === name) || name : display(name);
            return '{' + key + '}';
        });
    }

    function summary(item, kind) {
        if (item.on === false) return t('已停用');
        if (skippedStep(kind)) return skippedStep(kind);
        if (kind === 'input') return files.length ? t('已选 {p0} 个文件').replace('{p0}',files.length) : t('预览时可添加样本');
        if (kind === 'compress') return !item.profile_mode || item.profile_mode==='target'?t('只压缩超限文件'):
            item.profile_mode==='custom' ? [item.dpi+' DPI','JPEG '+item.quality,item.grayscale&&t('灰度（黑白）')].filter(Boolean).join(' · ') :
                compressionModes()[item.profile_mode];
        if (kind === 'ocr') return [item.rotate && t('自动转正'),
            item.scope==='range'?item.range:pageScopes()[item.scope],
            item.skip_text && t('跳过已有文字的页面')].filter(Boolean).join(' · ');
        if (kind === 'split') {
            if (item.mode === 'count') return t('每 {p0} 页一份').replace('{p0}', item.n);
            return item.mode === 'range' && item.range ? item.range : inputModes[item.mode];
        }
        if (kind === 'read' && !item.profile) return t('自动判断单据类型，读取所需内容');
        if (kind === 'read') return [item.profile.replace(/\.json$/i, ''),
            types.length && t('包含 {p0} 种单据').replace('{p0}',types.length), rotatesHere(item, data.steps) && t('自动转正')]
            .filter(Boolean).join(' · ');
        if (kind==='output' && item.action!=='save') return [item.action==='both' && locationName(item),
            item.print.delivery==='direct'?t('首页拖入直接打印'):t('预览后打印'),printSummary(item.print)].filter(Boolean).join(' · ');
        if (kind === 'output') return [locationName(item),item.review_all ? t('保存前确认一次') : t('自动保存副本'),
            item.open && t('保存后打开输出文件夹')].filter(Boolean).join(' · ');
        if (kind === 'dedup') return item.keys.map(label).join(' + ');
        if (kind === 'classify') return archivePending() ? t('选择配置后自动生成') : t('每份只进入一个分支');
        if (kind === 'other') return item.review ? t('未匹配时请我核对') : t('继续处理');
        if (kind === 'branch') {
            const type = typeRule(item)?.value;
            if (type) {
                const matches = profiles.filter(p => typeName(p.name) === typeName(type));
                if (profiles.length && !matches.length) return t('请重新指定单据类型');
                if (item.name === type && matches.length === 1) return keywords(matches[0],profiles.length > 1);
                return t('识别为「{p0}」').replace('{p0}',()=>type);
            }
            const join = item.mode === 'all' ? t('满足全部') : t('满足任一');
            const rules = item.rules.map(r => [label(r.key), operators[r.op],
                ['filled','empty'].includes(r.op) ? '' : r.value].filter(Boolean).join(' '));
            return (rules.length > 1 ? join + ' · ' : '') + rules.join(' / ');
        }
        const layouts = item.use_profile ? profilesFor(item) : [];
        let format = item.use_profile ? (layouts.length === 1 ? layouts[0].pattern :
            nameFormat()) : patternText(item.pattern,item);
        if (kind === 'folder' && item.pattern === '{类型}') {
            const matches = profilesFor(item);
            format = matches.length===1 ? matches[0].name : t('按单据类型建文件夹');
        }
        const position = kind === 'affix' ? affixPositions()[item.side] + ' · ' : '';
        return (item.conditional ? t('有条件') + ' · ' : '') + position + format;
    }

    function el(tag, cls, ...children) {
        const e = document.createElement(tag);
        e.className = cls;
        e.append(...children.filter(c => c != null));
        return e;
    }

    const icons = {
        print:'M6 9V3h12v6M6 17H3V9h18v8h-3M6 14h12v7H6zM17 11.5h1',
        eye:'M2 12Q12-4 22 12Q12 28 2 12ZM15 12a3 3 0 1 1-6 0 3 3 0 1 1 6 0Z',
        back:'M20 12H4m6-6-6 6 6 6',
        split:'M5 3h14v6H5zM5 15h14v6H5zM3 12h3m4 0h4m4 0h3',
        compress:'M3 3l6 6H4m5 0V4m12-1-6 6h5m-5 0V4M3 21l6-6H4m5 0v5m12 1-6-6h5m-5 0v5',
        ocr:'M4 9V4h5m6 0h5v5M4 15v5h5m6 0h5v-5M8 9h8m-8 3h8m-8 3h4',
        modules:'M3 3h7v7H3ZM14 3h7v7h-7ZM3 14h7v7H3ZM14 14h7v7h-7Z',
        scan:'M4 8V4h4m8 0h4v4M4 16v4h4m8 0h4v-4M8 9h8m-8 3h8m-8 3h5',
        play:'M6 4v16l14-8Z',
        setup:'M4 6h7m4 0h5M4 18h3m4 0h9M4 12h11m4 0h1M11 4v4m4 2v4m-8 2v4',
        input:'M8 3h8l5 5v10H8ZM16 3v5h5M4 7v14h13M11 12h6m-6 3h4',
        read:'M8 3H4v5m12-5h4v5M4 16v5h4m12-5v5h-4M8 8h8m-4 0v8m-2 0h4',
        dedup:'M14 14a6 6 0 1 1-12 0 6 6 0 1 1 12 0Zm8-5A6 6 0 1 1 10 9a6 6 0 1 1 12 0Z',
        rename:'M13 4H5a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2h13a2 2 0 0 0 2-2v-6M9 15l1-4 8-8a2.2 2.2 0 0 1 3 3l-8 8Z',
        classify:'M4 20v-3q0-4 4-4h8q4 0 4 4v3M12 13V4m-4 4 4-4 4 4',
        branch:'M4 5h16l-6 7v6l-4 2v-8Z', other:'M4 4v3q0 4 4 4h8q4 0 4-4V4M12 11v10m-4-4 4 4 4-4',
        affix:'M3 3h9l9 9-9 9-9-9Zm5 4a1 1 0 1 0 0 2 1 1 0 1 0 0-2',
        folder:'M3 5h7l2 3h9v12H3ZM3 10h18',
        output:'M3 19V5h7l2 3h8v3M3 19l3-8h16l-3 8Z',
        lock:'M6 10V8a6 6 0 0 1 12 0v2M5 10h14v11H5ZM12 14v3',
        up:'M12 20V4m-7 7 7-7 7 7', down:'M12 4v16m-7-7 7 7 7-7',
        minus:'M5 12h14', plus:'M12 5v14M5 12h14', x:'m6 6 12 12M18 6 6 18',
        trash:'M4 6h16M6 6l1 15h10l1-15m-9 0V3h6v3m-5 4v7m4-7v7',
        copy:'M8 8h13v13H8ZM16 5V3H3v13h2', expand:'m6 9 6 6 6-6', collapse:'m6 15 6-6 6 6',
        arrow:'M4 12h16m-6-6 6 6-6 6', next:'m9 6 6 6-6 6', check:'m5 12 4 4L19 6',
        more:'M5 12h.05M12 12h.05M19 12h.05', grip:'M9 5h.05m6 0h.05M9 12h.05m6 0h.05M9 19h.05m6 0h.05'
    };
    function icon(name) {
        const ns = 'http://www.w3.org/2000/svg';
        const svg = document.createElementNS(ns, 'svg');
        const path = document.createElementNS(ns, 'path');
        svg.setAttribute('aria-hidden','true');
        svg.setAttribute('viewBox','0 0 24 24');
        path.setAttribute('d',icons[name]);
        path.setAttribute('stroke','currentColor');
        path.setAttribute('stroke-width',['more','grip'].includes(name) ? '3.3' : '1.75');
        path.setAttribute('stroke-linecap','round');
        path.setAttribute('stroke-linejoin','round');
        path.setAttribute('fill','none');
        svg.append(path);
        return svg;
    }

    function text(value, cls = '', tag = 'span') {
        const e = el(tag, 'ellipsis ' + cls, value);
        e.title = value;
        return e;
    }

    function btn(name, click, glyph, cls = '') {
        const b = el('button', cls, glyph && icon(glyph), text(name));
        b.title = name;
        b.addEventListener('click', e => { e.stopPropagation(); click(b); });
        return b;
    }
    function tool(name, glyph, click) {
        const b = btn(name, click, glyph, 'icon');
        b.lastChild.remove();
        b.setAttribute('aria-label', name);
        return b;
    }
    function toggle(name, checked, change) {
        const b = el('button', 'switch');
        b.setAttribute('role', 'switch');
        b.setAttribute('aria-label', name);
        b.setAttribute('aria-checked', checked);
        b.title = name;
        b.addEventListener('click', e => { e.stopPropagation(); change(!checked); });
        return b;
    }
    function notice(message) {
        clearTimeout(noticeTimer);
        const n = get('notice');
        n.textContent = message;
        n.hidden = false;
        noticeTimer = setTimeout(() => n.hidden = true, 3200);
    }
    function closeMenu() {
        popup.hidden = true;
        popup.replaceChildren();
    }

    function moduleCopy(spec, status) {
        return el('span','module-copy',text(spec.title,'module-title'),
            el('span','hint',spec.hint),status ? el('span','module-status',status) : null);
    }

    function menu(source, rows, point = null) {
        menuSource = source;
        const buttons = rows.map(([name, fn, glyph, enabled = true, spec, reason]) => {
            const b = btn(name, () => { closeMenu(); fn(); }, glyph);
            if (spec) {
                b.lastChild.replaceWith(moduleCopy(spec,reason));
                b.title = [name,spec.hint,reason].filter(Boolean).join(' · ');
            }
            b.disabled = !enabled;
            b.setAttribute('role','menuitem');
            return b;
        });
        popup.replaceChildren(...buttons);
        popup.classList.toggle('module-picker', !!popup.querySelector('.module-copy'));
        popup.hidden = false;
        popup.scrollTop = 0;
        // The menu is fixed in the WebView. Use viewport CSS pixels for both
        // pointer and element anchors, including after zooming or scrolling.
        const r = source.getBoundingClientRect();
        const width = popup.offsetWidth, height = popup.offsetHeight, margin = 7;
        const maxX = innerWidth - width - margin, maxY = innerHeight - height - margin;
        let x = point ? point.x : r.left;
        let y = point ? point.y : r.bottom + 4;
        if (x > maxX) x = (point ? point.x : r.right) - width;
        if (y > maxY) y = (point ? point.y : r.top - 4) - height;
        popup.style.left = Math.max(margin, Math.min(x, maxX)) + 'px';
        popup.style.top = Math.max(margin, Math.min(y, maxY)) + 'px';
        const first = popup.querySelector('button:enabled');
        if (first) {
            first.focus({preventScroll:true});
            if (first.offsetTop + first.offsetHeight > popup.clientHeight)
                first.scrollIntoView({block:'nearest'});
        }
    }

    function select(id, reveal = false) {
        const target = cards.get(id);
        if (!target) return;
        selected = id;
        for (const [key, card] of cards) card.classList.toggle('selected', key === id);
        inspect(true);
        if (reveal) {
            target.scrollIntoView({block:'nearest'});
            target.focus({preventScroll:true});
        }
    }

    function changed(id, key = '') {
        trial = null;
        if (id) selected = id;
        send('change', {data, selected, mergeKey:key});
        if (key) {
            updateSummaries();
        } else {
            draw();
            inspect(Boolean(id));
            if (id) cards.get(id)?.focus({preventScroll:true});
        }
        if (!editing) renderRun();
    }

    function changeField(item, key, value, mergeKey) {
        if (item[key] === value) return;
        item[key] = value;
        changed(null, mergeKey);
    }

    function move(item, dest, index) {
        const {list} = locate(item.id);
        const previous = list.indexOf(item);
        if (dest === list && previous < index) index--;
        if (index < 0 || index > dest.length || (dest === list && previous === index)) return;
        if (dest !== data.steps && !actions.includes(item.kind) && item.kind) {
            notice(t('此处不能添加该步骤。'));
            return;
        }
        if (item.kind) {
            const problem = placement(item.kind,dest,index,item);
            if (problem) { notice(problem); return; }
        }
        list.splice(previous, 1);
        dest.splice(index, 0, item);
        folded.clear();
        changed(item.id);
    }

    function destinations(source, s, point) {
        menu(source, [data,...lanes()].filter(scope => !scope.steps.includes(s)).map(scope => [
            scope === data ? t('公共步骤') : scope.name || names.other,
            () => move(s, scope.steps, scope.steps.length), 'arrow'
        ]), point);
    }

    // Both insertion and drag use the host catalogue, including its order constraints.
    function placement(kind, list, index, moving=null) {
        const spec=specs[kind], common=list===data.steps;
        if (!spec || (!common && !spec.branch)) return t('此处不能添加该步骤。');
        const next=list.filter(s=>s!==moving);
        if(!spec.repeatable) {
            const paths = common ? [next, ...lanes().map(b=>b.steps)] : [next,data.steps];
            if(paths.some(path=>path.some(s=>s!==moving && s.kind===kind)))
                return t('此步骤只能添加一次。');
        }
        if(!common)return '';
        const prior=next.slice(0,index), following=next.slice(index);
        if(spec.requires.some(k=>!prior.some(s=>s.kind===k && s.on)))
            return t('请先添加并启用「{p0}」。').replace('{p0}',names[spec.requires[0]]);
        const wrong=prior.find(s=>spec.before.includes(s.kind));
        const missing=following.find(s=>specs[s.kind].before.includes(kind) || spec.requires.includes(s.kind));
        if(wrong||missing) return t('请将「{p0}」放在「{p1}」之前。')
            .replace('{p0}',names[wrong?kind:missing.kind]).replace('{p1}',names[wrong?wrong.kind:kind]);
        return '';
    }

    function addModule(kind,list,index){
        const problem=placement(kind,list,index);
        if(problem) {notice(problem);return;}
        const s=newStep(kind);
        list.splice(index,0,s);
        changed(s.id);
        select(s.id,true);
    }

    const printSpec=()=>({title:t('批量打印'),hint:t('预设打印参数，选择预览后打印或从首页直接打印。')});
    function addPrinting() {
        if (!printActive()) {
            data.output.action=data.steps.some(s=>s.on)?'both':'print';
            changed('output');
        }
        select('output',true);
    }
    function insertMenu(button, list, index, point) {
        const available=modules.filter(m=>list===data.steps || m.branch);
        const rows=available.map(m=>{
            const reason=placement(m.kind,list,index);
            return [m.title,()=>addModule(m.kind,list,index),m.kind,!reason,m,reason];
        });
        if(list===data.steps)rows.push([t('批量打印'),addPrinting,'print',true,printSpec()]);
        menu(button,rows,point);
    }

    function cataloguePanel(){
        panel.append(hint(t('点击模块添加到流程，再设置参数。')));
        const grid=el('div','catalogue');
        for(const spec of modules){
            let at=data.steps.length;
            while(at>=0 && placement(spec.kind,data.steps,at))at--;
            const problem=at<0?placement(spec.kind,data.steps,data.steps.length):'';
            const existing=data.steps.find(s=>s.kind===spec.kind);
            const jump=problem && !spec.repeatable && existing;
            const b=btn(spec.title,()=>{
                if(jump)select(existing.id,true);
                else if(problem)notice(problem);
                else addModule(spec.kind,data.steps,at);
            },null,'module-option');
            const status=jump?t('已添加，点击设置'):problem;
            b.replaceChildren(el('span','tile '+spec.kind,icon(spec.kind)),
                moduleCopy(spec,status),icon(jump?'next':'plus'));
            b.title=[spec.title,spec.hint,status].filter(Boolean).join(' · ');
            if(problem&&!jump)b.disabled=true;
            grid.append(b);
        }
        const printButton=btn(t('批量打印'),addPrinting,null,'module-option');
        printButton.replaceChildren(el('span','tile',icon('print')),moduleCopy(printSpec(),
            printActive()?t('已添加，点击设置'):''),icon(printActive()?'next':'plus'));
        grid.append(printButton);
        panel.append(grid);
    }

    function addBranch() {
        const used = new Set(group().branches.map(b => b.name));
        let count = used.size + 1;
        const type = types.find(n => !typeRoutes(n).length);
        let name = type;
        while (!name || used.has(name)) name = t('分支 {p0}').replace('{p0}',count++);
        const created = branch(name,type);
        // An extra condition must not silently overlap every multi-page document.
        if (types.length && !type) created.rules[0].value='';
        group().branches.push(created);
        folded.delete(group().id);
        changed(created.id);
    }

    function copy(item, kind, list) {
        const copied = structuredClone(item);
        copied.id = uid();
        if (kind === 'branch') {
            copied.name = item.name + ' (2)';
            for (const s of copied.steps) s.id = uid();
        }
        list.splice(list.indexOf(item) + 1, 0, copied);
        changed(copied.id);
    }

    function toolsFor(id, source, point) {
        const {item, kind, list, scope} = locate(id);
        if (!list) return [];
        const pos = list.indexOf(item);
        const tools = [
            [t('上移'), () => move(item,list,pos-1), 'up', pos>0],
            [t('下移'), () => move(item,list,pos+2), 'down', pos<list.length-1]
        ];
        if (actions.includes(kind)) {
            tools.push([t('移动到'), () => destinations(source,item,point), 'other', Boolean(group())]);
        }
        if (specs[kind]?.repeatable || kind === 'branch') tools.push([t('复制'), () => copy(item,kind,list), 'copy']);
        tools.push([t('删除'), () => {
            list.splice(pos, 1);
            changed(scope && scope !== data ? scope.id : group()?.id || 'input');
        }, 'trash', kind !== 'branch' || list.length>1]);
        return tools;
    }

    function stepMenu(source, id, point) {
        const {item,kind,list} = locate(id);
        const rows = [[t('设置'), () => select(id), 'next']];
        if (item.kind) {
            if(!skippedStep(kind))rows.push([item.on ? t('停用') : t('启用'), () => changeField(item,'on',!item.on), 'check']);
            rows.push([t('添加步骤'), () => insertMenu(source,list,list.indexOf(item)+1,point), 'plus']);
        }
        menu(source, [...rows, ...toolsFor(id,source,point)], point);
    }

    function card(item, kind, cls, content, compact = false) {
        const id = item.id;
        const e = el('div',cls);
        e.dataset.id = id;
        e.tabIndex = 0;
        e.setAttribute('role','group');
        e.classList.toggle('selected',selected === id);
        e.classList.toggle('inactive',item.on === false || Boolean(skippedStep(kind)));
        e.addEventListener('click', () => select(id));
        e.append(content);
        if (item.kind) {
            e.draggable = true;
            if (!compact && !skippedStep(kind)) e.append(toggle(t('启用'),item.on, on => {
                item.on = on;
                changed(id);
            }));
        }
        if (['input','output','other'].includes(kind)) {
            e.append(tool(t('设置'),'next',() => select(id)));
        } else {
            e.append(tool(t('更多操作'),'more',source => stepMenu(source,id)));
            e.addEventListener('contextmenu',event => {
                event.preventDefault();
                const point = event.button === 2 || event.pointerType === 'touch'
                    ? {x:event.clientX, y:event.clientY} : null;
                stepMenu(e,id,point);
            });
        }
        cards.set(id,e);
        return e;
    }

    function contents() {
        return el('div','info fill', text('','','h3'), text('','hint summary','div'));
    }

    function updateSummaries() {
        for (const [id,e] of cards) {
            const {item,kind} = locate(id);
            const message = own(errors,id) ? errors[id] : '';
            const awaiting = kind === 'read' && item.on && !item.profile && message===t('请先选择 OCR 配置或新建配置。');
            const issue = !!message && !awaiting;
            const name = title(item,kind), description = issue ? message : summary(item,kind);
            e.classList.toggle('invalid',Boolean(issue));
            e.classList.toggle('unmatched',kind === 'branch' && !!typeRule(item) &&
                !!profiles.length && !types.includes(typeName(typeRule(item).value)));
            e.setAttribute('aria-label',name + ' · ' + description);
            const caption = e.querySelector('h3'), detail = e.querySelector('.summary');
            caption.textContent = caption.title = name;
            detail.textContent = detail.title = description;
        }
        const warning = get('step-error');
        const test = get('profile-trial');
        if (test) {
            const problem = Object.values(errors)[0];
            test.disabled = !!problem;
            test.title = problem || t('预览一份');
        }
        if (warning) {
            const e = cards.get(selected);
            // Keep focus and the input position stable while typing e.g. 0.5.
            // The limit control has its own message below the input.
            const sizing = panel.querySelector('.size-field input');
            warning.hidden = (sizing && sizing.getAttribute('aria-invalid')==='true') ||
                !e?.classList.contains('invalid');
            warning.textContent = warning.hidden ? '' : errors[selected];
        }
    }

    function slot(list, i, last = false) {
        const b = last
            ? btn(t('添加步骤'), b => insertMenu(b,list,i), 'plus','add')
            : tool(t('添加步骤'), 'plus', b => insertMenu(b,list,i));
        const target = last ? b : el('div','slot',b);
        target.dropPosition = {list,index:i};
        return target;
    }

    function stepCard(s, kind = s.kind, compact = false) {
        const cls = kind === 'classify' && s.on ? 'group-head' : 'step';
        const fixed = ['input','output'].includes(kind);
        const content = document.createDocumentFragment();
        const glyph=kind==='output' && printActive()?'print':kind;
        content.append(el('span','grip',kind==='output'?null:icon(fixed ? 'lock' : 'grip')),
            compact ? icon(glyph) : el('span','tile ' + kind, icon(glyph)), contents());
        if(kind==='output')content.append(btn(t('输出方式'),()=>select('output',true),'setup','link'));
        if (kind === 'read' && s.on) {
            if (!bound(s)) content.append(btn(t('选择 OCR 配置'),()=>{
                select(s.id);
                send('chooseProfile');
            },'folder','primary choose-config'));
            else content.append(btn(t('查看识别规则'),() => select(s.id,true),'setup','link'));
        }
        if (kind === 'input') {
            if (files.length) content.append(btn(t('管理文件'),()=>send('manageFiles'),null,'link'));
            content.append(btn(t('添加样本'),() => send('chooseFiles'),'plus','link'));
        }
        if (kind === 'classify' && s.on && !archivePending()) {
            content.append(btn(t('增加分支'),addBranch,'plus','link'),
                tool(t('展开或折叠'),folded.has(s.id)?'expand':'collapse',() => {
                    if (folded.has(s.id)) folded.delete(s.id);
                    else folded.add(s.id);
                    selected = s.id;
                    draw();
                    inspect(true);
                }));
        }
        return card(s,kind,cls,content,compact);
    }

    function lane(b, fallback = false) {
        const expanded = !fallback || !b.review || b.steps.length;
        const box = el('div','lane' + (fallback ? ' other' : ''));
        box.append(card(b, fallback?'other':'branch','lane-head',contents(),true));
        if (expanded) {
            box.classList.add('expanded');
            b.steps.forEach((s,i) => {
                if (i) box.append(slot(b.steps,i));
                box.append(stepCard(s,s.kind,true));
            });
            box.append(el('div','slot'),slot(b.steps,b.steps.length,true));
        }
        return box;
    }

    function classify(s) {
        const wrap = el('section','block',stepCard(s));
        if (archivePending()) {
            wrap.append(el('div','pending-routes',icon('classify'),
                el('div','fill',el('h3','',t('按每种单据的格式取名，分别存到同名文件夹')),
                    hint(t('选好配置后，这里会显示每种单据的处理步骤。')))));
            return wrap;
        }
        if (folded.has(s.id)) return wrap;
        const count = Math.min(3,s.branches.length);
        const stem = cls => el('div','stem ' + cls, ...Array.from({length:count},()=>el('i','')));
        wrap.append(el('div','fork',stem(''),el('div','lanes',...s.branches.map(b=>lane(b))),
            stem('reverse'),lane(s.other,true)));
        return wrap;
    }

    function draw() {
        closeMenu();
        cards.clear();
        const result = [stepCard(data.input,'input')];
        if(!data.steps.length && !printActive()) {
            const add=btn(t('添加第一个模块'),b=>insertMenu(b,data.steps,0),'plus','primary');
            const starter=el('div','first-module',add,hint(t('可单独使用一个模块，也可按顺序组合多个模块。')));
            result.push(starter);
        }
        data.steps.forEach((s,i) => {
            result.push(slot(data.steps,i),s.kind === 'classify' && s.on ? classify(s) : stepCard(s));
        });
        if(data.steps.length || printActive()) result.push(slot(data.steps,data.steps.length));
        result.push(stepCard(data.output,'output'));
        sequence.replaceChildren(...result);
        if (!cards.has(selected)) selected = data.input.id;
        cards.get(selected).classList.add('selected');
        updateSummaries();
    }

    const hint = v => el('p','hint',v);
    const prompt = v => el('p','prompt',v);
    const section = name => text(name,'subhead','h3');
    const setting = (name, control, detail) => el('label','setting',text(name,'caption'),control,detail && hint(detail));
    const choice = (name, item, key) => el('div','option',text(name,'caption'),
        toggle(name,Boolean(item[key]),v=>changeField(item,key,v)));

    function input(name, value, apply, placeholder = '') {
        const e = el('input','');
        e.value = value;
        e.title = value || name;
        e.placeholder = placeholder;
        e.setAttribute('aria-label',name);
        // Compose on the real input. A host validation reply must not replace it.
        const mergeKey = selected + ':' + uid();
        e.addEventListener('input', () => {
            e.title = e.value || name;
            apply(e.value,mergeKey);
        });
        return e;
    }

    function edit(name, item, key) {
        return input(name,item[key],(v,k)=>changeField(item,key,v,k));
    }

    function selectBox(name, value, options, apply) {
        const box = el('select','');
        box.setAttribute('aria-label',name);
        for (const [key,caption] of Object.entries(options)) {
            const option = new Option(caption,key);
            option.title = caption;
            box.append(option);
        }
        box.value = String(value);
        box.title = box.selectedOptions[0]?.text || name;
        box.addEventListener('change',()=>apply(box.value));
        return box;
    }

    function options(name,item,key,choices) {
        return setting(name,selectBox(name,item[key],choices,v=>changeField(item,key,
            typeof item[key]==='boolean' ? v==='true' : v)));
    }

    function inputPanel(){
        if(files.length)panel.append(text(files.join('、'),'hint batch-names','p'));
        cataloguePanel();
    }

    function splitPanel(s) {
        const modes=Object.fromEntries(specs.split.choices.mode.map(k=>[k,inputModes[k]]));
        panel.append(options(t('拆分方式'),s,'mode',modes));
        if (s.mode === 'count') {
            const name = t('每个拆分文件的页数');
            const n = input(name,s.n,(v,k)=>changeField(s,'n',/^\d{1,7}$/.test(v) ? Number(v) : 0,k));
            n.inputMode = 'numeric';
            panel.append(setting(name,n),options(t('最后一份页数不足时'),s,'tail',
                {review:t('请我核对'),keep:t('直接保留')}),hint(t('按页数分组不检查正反面是否配对。')));
        }
        if (s.mode === 'range') {
            const name = t('按页码范围'), box = edit(name,s,'range');
            box.placeholder = '1-2,3,4-6';
            panel.append(setting(name,box));
        }
        panel.append(options(t('拆分后的文件名'),s,'naming',
            {keep:t('保留原文件名'),number:t('原文件名 + 序号'),pages:t('原文件名 + 页码')}),
            hint(t('每个 PDF 单独计页。后续的重命名步骤可以改写文件名。')));
    }

    function ocrPanel(s) {
        panel.append(hint(specs.ocr.hint),
            ...pageControls(s,t('识别范围')),
            hint(data.steps.slice(0,data.steps.indexOf(s)).some(step=>step.kind==='split' && step.on) ?
                t('按拆分后的每份文件计页，未选页保留。'):t('按原 PDF 计页，未选页保留。')),
            choice(t('跳过已有文字的页面'),s,'skip_text'), choice(t('自动转正'),s,'rotate'),
            prompt(t('只想按内容取名？用「{p0}」和「{p1}」就够了，可以跳过这一步。')
                .replace('{p0}',names.read).replace('{p1}',names.rename)));
    }

    function limitBytes(raw) {
        // Decimal MB in hundredths, as in the native compression dialog. Do
        // not round extra digits or fall back to the previous value on error.
        const clean = raw.normalize('NFKC').trim().replace(',', '.').replace(/^\./, '0.');
        if (!/^\d{1,4}(?:\.\d{0,2})?$/.test(clean)) return 0;
        const [whole, fraction=''] = clean.split('.');
        return (Number(whole) * 100 + Number(fraction.padEnd(2,'0'))) * 10000;
    }

    function compressionPanel(s) {
        panel.append(options(t('压缩方式'),s,'profile_mode',compressionModes()));
        if (s.profile_mode!=='target') {
            if (s.profile_mode==='custom') {
                panel.append(numbers(t('图片分辨率')+' (72–600 DPI)',s,'dpi',3),
                    numbers(t('图片质量')+' (40–100)',s,'quality',3),
                    choice(t('转为灰度（会移除颜色）'),s,'grayscale'));
            }
            panel.append(hint(t('按档位压缩不限制文件大小。可在测试预览中查看压缩效果。')));
            return;
        }
        const name = t('单个 PDF 的大小上限');
        const presets = el('div','size-presets');
        presets.setAttribute('role','group');
        presets.setAttribute('aria-label', name);
        const unit = t('MB');
        const box = input(name + ' (' + unit + ')', s.limit_bytes ? String(s.limit_bytes / 1000000) : '',
            (value,key) => apply(limitBytes(value),key), t('例如 1.5'));
        box.inputMode = 'decimal';
        box.autocomplete = 'off';
        box.setAttribute('aria-describedby','size-help');
        const field = el('span','size-field',box,el('span','size-unit',unit));
        const help = hint('');
        help.id = 'size-help';
        help.setAttribute('aria-live','polite');
        function sync() {
            box.setAttribute('aria-invalid', String(!s.limit_bytes));
            help.classList.toggle('size-invalid',!s.limit_bytes);
            help.textContent = s.limit_bytes ? t('可输入小数，最多两位。') :
                t('请输入 0.01 到 9999.99 之间的 MB 数值，最多两位小数。');
            const label=heading.querySelector('h2');
            label.textContent = label.title = title(s);
            for (const button of presets.children)
                button.setAttribute('aria-pressed', String(Number(button.dataset.limit)===s.limit_bytes));
        }
        function apply(bytes,key) {
            changeField(s,'limit_bytes',bytes,key);
            sync();
        }
        for (const mb of [1,2,3,5,10]) {
            const button=btn(mb+' '+unit,()=>{
                box.title = box.value = String(mb);
                apply(mb*1000000,uid());
            });
            button.dataset.limit=String(mb*1000000);
            presets.append(button);
        }
        box.addEventListener('blur',()=>{
            if (s.limit_bytes) box.title = box.value = String(s.limit_bytes/1000000);
        });
        const caption=el('label','setting',text(name,'caption'),field);
        panel.append(el('div','size-limit',caption,presets,help),
            hint(t('只保存小于上限的副本。已达标的文件保留原画质。')),
            el('hr',''),hint(t('点「使用流程」处理这批文件。下次还想用这个上限，点「保存流程」。')));
        sync();
    }

    function numbers(name,item,key,digits) {
        const box=input(name,item[key] || '',(v,k)=>{
            const value=v.normalize('NFKC').trim();
            changeField(item,key,/^\d+$/.test(value) && value.length<=digits ? Number(value) : 0,k);
        });
        box.inputMode='numeric';
        return setting(name,box);
    }

    function pageControls(item,caption) {
        const result=[options(caption,item,'scope',pageScopes())];
        if(item.scope==='range') {
            const field=edit(t('指定页码'),item,'range');
            field.placeholder=t('例如 1-3,5,8');
            result.push(setting(t('指定页码'),field));
        }
        return result;
    }

    function printerOptions(p) {
        const pair=(...children)=>el('div','setting-pair',...children);
        const paperOptions={'':t('打印机默认'),...(Object.keys(printerPapers).length?printerPapers:
            {A4:'A4',A3:'A3',A5:'A5',B5:'B5',Letter:'Letter',Legal:'Legal'})};
        if(p.paper && !own(paperOptions,p.paper))paperOptions[p.paper]=p.paper;
        const preset=btn(p.printer||t('打印时选择'),()=>send('choosePrinter'),'print','wide printer-pick');
        preset.title=p.printer || t('打印时选择');
        const delivery=el('div','delivery-options');
        delivery.setAttribute('role','group');
        delivery.setAttribute('aria-label',t('从首页拖入 PDF 时'));
        for(const [mode,caption] of [['preview',t('预览后打印')],['direct',t('直接打印')]]) {
            const action=btn(caption,()=>send('printDelivery',{mode}));
            action.setAttribute('aria-pressed',String(p.delivery===mode));
            delivery.append(action);
        }
        const controls=el('div','output-controls',
            el('div','setting',text(t('从首页拖入 PDF 时'),'caption'),delivery),
            hint(p.delivery==='direct'?t('拖入直接打印，点击选文件可先预览。'):
                t('先查看纸张排版，点击「打印」后才会送印。')),
            el('div','setting',text(t('打印机'),'caption'),preset),
            pair(numbers(t('份数'),p,'copies',3),options(t('纸张大小'),p,'paper',paperOptions)),
            options(t('文件之间'),p,'combine',{false:t('每份另起一张纸'),true:t('跨文件连续排版')}),
            hint(p.combine?t('适合拼印单页发票。不同文件可排在同一张纸上。'):t('适合合同和单据。每份文件独立提交。')),
            pair(options(t('纸张方向'),p,'orientation',{auto:t('自动'),portrait:t('纵向'),landscape:t('横向')}),
                 options(t('颜色'),p,'color_mode',{color:t('彩色'),grayscale:t('灰度（黑白）')})),
            options(t('排版方式'),p,'layout',{normal:t('普通打印'),booklet:t('小册子（对折）')}));
        if(p.layout==='booklet') {
            controls.append(options(t('装订方式'),p,'booklet_binding',{left:t('左侧装订'),right:t('右侧装订')}),
                options(t('打印面'),p,'booklet_sides',{both:t('双面（自动双面打印机）'),
                    front:t('仅正面（手动双面第 1 步）'),back:t('仅反面（手动双面第 2 步）')}));
        } else {
            controls.append(options(t('单双面'),p,'duplex',duplexOptions()),
                options(t('每面页数与排列方式'),p,'nup',layoutsForPrint()),
                options(t('页面缩放'),p,'scale_mode',{fit:t('适合纸张'),shrink:t('缩小过大页面'),actual:t('实际大小（100%）')}));
        }
        const more=el('details','print-more',el('summary','',t('更多设置')));
        more.open=panel.dataset.printMore==='1' || Boolean(errors.output && p.scope==='range');
        more.addEventListener('toggle',()=>{if(more.isConnected)panel.dataset.printMore=more.open?'1':'';});
        more.append(options(t('文件顺序'),p,'order',{input:t('添加顺序'),name:t('文件名')}),
            ...pageControls(p,t('打印页码')),
            options(t('奇偶页筛选'),p,'subset',{all:t('全部页'),odd:t('仅奇数页'),even:t('仅偶数页')}),
            hint(t('按每份 PDF 的页码筛选。')),
            setting(t('页边距'),selectBox(t('页边距'),p.margin_mm,
                {0:t('无边距（充满可打印区）'),5:t('窄边距 5 毫米'),10:t('常规边距 10 毫米'),20:t('宽边距 20 毫米')},
                v=>changeField(p,'margin_mm',Number(v)))));
        if (p.layout!=='booklet' && Number(p.nup)>2)
            more.append(options(t('多页填充顺序'),p,'cell_order',{row:t('先横向，再纵向'),column:t('先纵向，再横向')}));
        if(p.layout==='booklet'||p.nup!=='1')more.append(choice(t('显示页面边框'),p,'borders'));
        more.append(choice(p.layout==='booklet'?t('反转纸序'):t('反转页序'),p,'reverse'));
        controls.append(more);
        return controls;
    }

    function outputPanel(s) {
        panel.append(options(t('流程完成后'),s,'action',destinationsForFile()));
        if(!paperOnly()) {
            const location=selectBox(t('保存位置'),s.beside?'source':s.remember?'fixed':'workflow',
                {workflow:t('工作流输出'),source:t('各自原文件夹'),fixed:t('指定文件夹')},value=>{
                    s.remember=value==='fixed';
                    if(value==='source')s.beside=true;
                    else delete s.beside;
                    changed();
                });
            const help=s.beside?t('不新建文件夹，原件保留。'):
                s.remember?null:t('首个 PDF 旁的「工作流输出」文件夹');
            panel.append(setting(t('保存位置'),location,help));
        }
        if(printActive()){
            if(!paperOnly())panel.append(hint(t('先保存全部副本，再打印。')));
            panel.append(printerOptions(s.print));
        }
        if(!paperOnly()) {
            if(printActive())panel.append(el('hr',''),section(t('保存设置')));
            panel.append(options(t('输出文件名冲突'),s,'conflict',{number:t('自动编号'),review:t('核对文件名'),skip:t('跳过已有文件')}),
                choice(t('保存前确认一次'),s,'review_all'),
                hint(s.review_all ? t('处理完先看文件名和保存位置，再一次保存整批。'):t('执行时自动保存副本，遇到问题才会停下。')),
                choice(t('保存后打开输出文件夹'),s,'open'));
            panel.append(prompt(t('仅保存副本，不覆盖已有文件。')));
        }
    }


    // Samples belong to the editor. Execution has its own window and inputs.
    const activeRead = () => data.steps.find(s => s.kind === 'read' && s.on);
    const bound = s => Boolean(s?.profile && profiles.length);
    const profileRequest = event => send(event, {sample});

    let entry = null, manual = false;
    function entryAction(action, index=-1) {
        const options = entry?.source && {...entry.source, rotate:entry.rotate, folder:entry.folder, beside:entry.beside};
        send('entry', {action,index,options});
    }

    function welcome(templates) {
        closeMenu();
        get('modes').hidden=get('editor').hidden=get('run').hidden=true;
        const main=get('start');
        main.hidden=false;
        const choices=el('div','task-choices');
        function task(glyph,name,description,fn) {
            const b=btn(name,fn,null,'start-task');
            b.replaceChildren(el('span','tile '+glyph,icon(glyph)),
                el('span','fill',el('strong','',name),el('span','hint',description)),icon('next'));
            choices.append(b);
        }
        const startWith=kind=>{
            showMode(true,'input');
            addModule(kind,data.steps,0);
        };
        task('read',t('按内容改文件名'),t('用单据上的日期、单位或编号取名，也能顺便拆开和分类。'),
            ()=>entryAction('start'));
        task('split',t('把一份 PDF 拆开'),t('每页存成一份，或每几页存成一份。'),()=>startWith('split'));
        task('ocr',names.ocr,t('在扫描件里查找和复制文字。'),()=>startWith('ocr'));
        task('print',t('批量打印'),printSpec().hint,()=>{manual=true;showMode(true,'input');addPrinting();});
        for(const item of templates) {
            task(item.kind,item.name,item.hint,()=>send('openTemplate',{key:item.key}));
        }
        task('modules',t('自己选步骤'),t('把多个操作组合起来，也可以设置不同的处理条件。'),
            ()=>{manual=true;showMode(true,'input');});
        const header=el('div','row welcome-header',el('h1','fill',t('你想怎么处理 PDF？')),
            btn(t('导入工作流'),()=>send('importTemplate'),'folder','link'));
        main.replaceChildren(el('div','quick-body welcome',header,
            el('p','lead',t('选一项开始。保存后，下次把 PDF 拖到首页的按钮上就行。')),choices));
        main.scrollTop=0;
    }

    // Display the configured filename pieces in order, without inventing OCR values.
    function exampleName(pattern) {
        const name=el('div','file-example');
        const raw=pattern.replace(/(?:\.pdf)+$/i,'')+'.pdf';
        for (const part of raw.split(/(\{[^{}]+\})/)) {
            if (!part) continue;
            if (part.startsWith('{') && part.endsWith('}')) name.append(el('span','name-part',part.slice(1,-1)));
            else name.append(part);
        }
        name.title=name.textContent;
        return name;
    }

    function exampleList() {
        const list=el('div','file-examples');
        for (const p of entry.patterns) {
            const row=el('div','file-result');
            const name=text(p.name,'fill','strong');
            const top=el('div','row',icon(entry.folder?'folder':'input'),name);
            if (entry.patterns.length>1 && !p.keywords?.length) top.append(text(t('缺少首页关键词，需手动核对'),'hint'));
            row.append(top,exampleName(p.pattern));
            list.append(row);
        }
        return list;
    }

    function entrySetup() {
        const source=entry.source;
        const count=entry.samples.length;
        const result=el('section','quick-output');
        const modeHelp=el('p','hint split-help');
        const pos=el('div','group-size');
        const split=selectBox(t('怎么拆分？'),source.mode,{
            file:t('不拆开，只改文件名'), page:t('每页存成一份'), count:t('每几页存成一份'), range:t('按页码范围')
        },v=>{
            source.mode=v;
            if(v==='count' && !(source.n>0))source.n=2;
            split.title=split.selectedOptions[0].text;
            splitControls();
            update();
        });
        const folder=selectBox(t('保存位置'),entry.beside?'source':entry.folder?'group':'workflow',
            {group:t('同类单据放进同一个文件夹'),workflow:t('工作流输出'),source:t('各自原文件夹')},()=>update());
        const rotate=el('input','');
        rotate.type='checkbox';
        rotate.checked=entry.rotate;
        const form=el('div','quick-choices',setting(t('怎么拆分？'),split),pos,modeHelp,
            el('label','quick-check',rotate,t('自动转正扫描页')),
            setting(t('保存位置'),folder));
        const pin=btn(t('保存到首页'),()=>entryAction('pin'),'check','primary');
        const build=btn(t('自己改步骤'),()=>entryAction('archive'),'setup','link');
        const tryOne=btn(count?t('预览与调整'):t('选一份 PDF 试试'),
            ()=>entryAction(count?'preview':'choose'),'eye','sample-action');
        const tryPanel=el('div','try-file',tryOne,hint(t('也可以直接拖进来。试用时不会保存 PDF。')));
        if(count) tryPanel.append(el('div','row',text(entry.samples.join('、'),'fill hint'),
            btn(t('重新选择'),()=>entryAction('clear'),null,'link')));
        const destination=el('div','hint save-location');
        const samples=el('div','example-host');
        result.append(el('h2','',t('文件名会变成什么样？')),
            hint(t('下面的日期、编号等会换成文件里读到的文字。')),samples,destination,tryPanel);
        const footer=el('div','quick-foot',build,el('div','fill'),pin);
        function splitControls(){
            pos.replaceChildren();
            pos.hidden=!['count','range'].includes(source.mode);
            if(pos.hidden)return;
            if(source.mode==='count'){
                const n=el('input','');
                n.type='number'; n.min='1'; n.max='1000000'; n.step='1';
                n.value=source.n || '';
                n.setAttribute('aria-label',t('每个拆分文件的页数'));
                n.oninput=()=>{source.n=n.validity.valid && n.value!=='' ? Number(n.value) : 0;update();};
                pos.append(el('label','row',t('每'),n,t('页存成一份')));
            } else {
                const ranges=el('input','');
                ranges.value=source.range;
                ranges.maxLength=4096;
                ranges.placeholder=t('例如 1-3,5');
                ranges.setAttribute('aria-label',t('按页码范围'));
                ranges.oninput=()=>{source.range=ranges.value;update();};
                pos.append(ranges);
            }
        }
        function update(sendChange=true) {
            const invalid=(source.mode==='count' && !source.n) ||
                (source.mode==='range' && !source.range.trim());
            entry.folder=folder.value==='group';
            entry.beside=folder.value==='source';
            folder.title=folder.selectedOptions[0].text;
            entry.rotate=rotate.checked;
            const help={
                file:t('例如，6 页的 PDF 还是一份文件。'),
                page:t('例如，6 页的 PDF 会变成 6 份文件。'),
                count:source.n ? t('例如，6 页的 PDF 会变成 {p0} 份文件。').replace('{p0}',Math.ceil(6/source.n)) :
                    t('每份页数须为正整数。'),
                range:t('例如 1-3,5')
            };
            modeHelp.textContent=help[source.mode];
            modeHelp.classList.toggle('needs-value',invalid);
            pin.disabled=build.disabled=tryOne.disabled=invalid;
            samples.replaceChildren(exampleList());
            destination.textContent=entry.beside ? t('不新建文件夹，原件保留。') :
                entry.folder ? t('在「工作流输出」里，每种单据一个文件夹。') :
                t('都放在「工作流输出」文件夹里。');
            if(sendChange)entryAction('settings');
        }
        rotate.onchange=()=>update();
        splitControls();
        update(false);
        return {form,result,footer};
    }

    function renderEntry() {
        const main = get('start');
        main.scrollTop=0;
        if (entry.saved) {
            main.replaceChildren(el('div','quick-body saved-entry',el('div','saved-check',icon('check')),
                el('h1','',t('已保存到首页')),text(entry.saved,'saved-title','h2'),
                el('p','lead',t('把 PDF 拖到首页这个按钮上，就会自动处理。原文件会保留。')),
                btn(entry.resume?t('返回当前流程'):t('完成'),()=>entryAction('done'),null,'primary')));
            return;
        }
        const active = entry.selected >= 0;
        const hasRules = entry.names.length>0;
        const body = el('div','quick-body');
        const back = btn(entry.resume?t('返回当前流程'):t('返回'),()=>entryAction('exit'),'back','link');
        const title=el('div','quick-heading',el('h1','fill',t('按内容改文件名')),back);
        const work=el('div','quick-sheet');
        const left=el('section','quick-form');
        body.append(title,work);
        if (hasRules) {
            const choices=Object.fromEntries(entry.names.map((n,i)=>[i,n]));
            const picker=selectBox(t('用哪套改名规则？'),entry.selected,choices,v=>entryAction('pick',Number(v)));
            if (!active) {
                const none=new Option(t('请选择改名规则'),'-1',true,true);
                none.disabled=true;
                picker.prepend(none);
                picker.title=none.text;
            }
            picker.id='entry-picker';
            left.append(setting(t('用哪套改名规则？'),picker),hint(t('这里是你在「识别命名并拆分」里保存的规则。')));
            const links=el('div','rule-links',btn(t('用 PDF 新建规则'),()=>entryAction('create'),'plus','link'));
            left.append(links);
            work.append(left);
            if (active) {
                const {form,result,footer}=entrySetup();
                left.append(form);
                work.append(result,footer);
                const info=el('details','quick-details',el('summary','',t('查看识别规则')));
                for(const p of entry.patterns)
                    info.append(el('div','detail-line',text(p.name,'','strong'),text(keywords(p,entry.patterns.length>1),'hint')));
                body.append(info);
            } else work.classList.add('single');
        } else {
            const drop=el('section','first-rule',
                el('span','tile read',icon('read')),el('h2','',t('文件名里要用哪些字？')),
                hint(t('先选一份 PDF，再用鼠标框住日期、单位或编号。')),
                btn(t('选 PDF，框出文字'),()=>entryAction('create'),'input','primary'),
                hint(t('也可以把 PDF 拖到这里。原文件会保留。')));
            work.classList.add('single');
            work.append(drop);
        }
        const links=left.querySelector('.rule-links') || el('div','rule-links centered');
        links.append(btn(t('导入规则'),()=>entryAction('import'),'folder','link'));
        if(entry.portable) links.append(btn(t('从安装版选取…'),()=>entryAction('installed'),null,'link'));
        if(!hasRules)body.append(links);
        main.replaceChildren(body);
    }

    function showMode(edit, id) {
        editing = edit;
        closeMenu();
        get('start').hidden=true;
        get('modes').hidden=false;
        get('run').hidden = edit;
        get('editor').hidden = !edit;
        const nav = get('modes');
        const tab = (name, glyph, side) => {
            const b = btn(name, () => showMode(side), glyph, editing === side ? 'current' : '');
            b.setAttribute('aria-pressed', String(editing === side));
            return b;
        };
        nav.replaceChildren(tab(t('编排步骤'),'classify',true),tab(t('测试预览'),'eye',false),
            el('div','fill'),btn(t('新建空白流程'),()=>{manual=false;send('blank');},'plus','new-blank'),
            btn(t('按内容改文件名'),()=>entryAction('start'),'scan','from-ocr'));
        if (editing) {
            if (id && !cards.has(id)) { folded.clear(); draw(); }
            select(id && cards.has(id) ? id : selected, true);
        } else renderRun();
    }

    function sampleSelect() {
        const options = Object.fromEntries(files.map((name,i) => [i, (i+1) + ' · ' + name]));
        const sel = selectBox(t('选择预览文件'), sample, options, v=>{
            sample=Number(v); trial=null;
            profileRequest('sample');
            if (!editing) renderRun();
        });
        sel.className='sample-list';
        return sel;
    }

    function profileTools(s, compact) {
        const block=el('div','profile-tools');
        if (!bound(s)) {
            block.append(hint(t('一套配置可以识别多种单据。选择「识别命名并拆分」里保存的配置，或用 PDF 框选新内容。')));
            block.append(btn(t('选择 OCR 配置'),()=>send('chooseProfile'),'folder','wide primary'));
            block.append(btn(t('在 PDF 上框选新配置'),()=>profileRequest('newProfile'),'plus','wide'));
            return block;
        }
        const choose=btn(t('更换或导入'),()=> send('chooseProfile'),'folder','link');
        const name=s.profile.replace(/\.json$/i,'');
        block.append(el('div','row config-line',text(name,'fill'),choose));
        if (!compact) profileButtons(block,false);
        return block;
    }

    function profileButtons(block, compact) {
        if (compact && files.length) block.append(sampleSelect());
        const create=btn(t('新建配置'),()=>profileRequest('newProfile'),'plus');
        const edit=btn(t('预览与调整'),()=>profileRequest('editProfile'),'eye');
        block.append(el('div','config-buttons',edit,create));
        if (compact && files.length) {
            const test=btn(t('预览一份'),()=>profileRequest('testProfile'),'eye','wide accent-light');
            test.id='profile-trial';
            block.append(test);
        }
    }

    function runStep(n, name, ...right) {
        return el('div','row run-head',el('span','ordinal',String(n)),text(name,'fill','h2'),...right);
    }

    function renderRun(){
        const start = get('run'), read=activeRead();
        const inputs = el('section','entry-pane');
        const add=btn(t('添加样本'),()=>send('chooseFiles'),'plus',files.length?'':'accent-light');
        const manage=btn(t('管理文件'),()=>send('manageFiles'),null,'link');
        inputs.append(runStep(1,t('测试样本'),...(files.length?[manage]:[]),add));
        if (files.length) {
            const count=t('已选 {p0} 个文件').replace('{p0}',files.length);
            inputs.append(el('div','run-content source-summary',text(count,'count'),
                text(files.join('、'),'hint fill')));
        } else inputs.append(el('div','run-content',hint(t('拖入 PDF 或点击「添加样本」。样本只用于预览。'))));

        const steps=el('section','entry-pane steps-summary');
        const editFlow=id=>showMode(true,id);
        const configured=data.steps.filter(s=>s.on && !skippedStep(s.kind));
        const configuredOutput=configured.length || printActive();
        const list=el('div','run-content route-table');
        for(const [index,step] of configured.entries()){
            const b=btn(title(step),()=>editFlow(step.id),step.kind,'route-btn');
            b.lastChild.classList.add('module-title');
            const detail=step.kind==='dedup'?t('正式执行时才检查重复项。'):summary(step,step.kind);
            b.append(text(detail,'fill format'),icon('next'));
            b.title=title(step)+' · '+detail;
            list.append(b);
            if(step.kind==='read'){
                const config=el('div','run-content',profileTools(step,false));
                list.append(config);
            }
            if(step.kind==='classify' && !archivePending()){
                for (const lane of [...step.branches,step.other]) {
                    const details=lane.steps.filter(a=>a.on && !skippedStep(a.kind)).map(a=>summary(a,a.kind)).join(' / ');
                    const line=btn(lane.name||names.other,()=>editFlow(lane.id),null,'route-btn');
                    line.lastChild.classList.add('kind-tag','tint'+index%3);
                    line.append(text(details||summary(lane,lane===step.other?'other':'branch'),'fill format'),icon('next'));
                    list.append(line);
                }
            }
        }
        if(printActive())list.append(btn(t('批量打印'),()=>editFlow('output'),'print','route-btn'));
        if(!configuredOutput)list.append(hint(t('请添加并启用至少一个模块。')));
        steps.append(runStep(2,t('流程步骤'),btn(t('编排步骤'),()=>editFlow('input'),'modules','link')),list);
        const output=el('section','entry-pane');
        output.append(runStep(3,t('输出设置'),btn(t('设置'),()=>editFlow('output'),'setup','link')),
            el('div','run-content',hint(summary(data.output,'output'))),
            el('div','run-content',hint(printActive()?t('测试预览不会保存或打印，即使开启了直接打印。'):
                t('预览不会保存文件。准备好后，点「使用流程」打开执行窗口。'))));
        const main=el('div','run-steps',inputs,steps,output);
        const firstError=Object.keys(errors)[0];
        if(firstError)main.prepend(btn(errors[firstError],()=>editFlow(firstError),'setup','fix-link'));
        const right=el('section','test-pane');
        const test=btn(trial?t('重新预览'):t('预览一份'),()=>profileRequest('testProfile'),'eye','try');
        test.disabled=!files.length || !configuredOutput || !!firstError || !!(read&&!bound(read));
        right.append(el('div','row run-head',text(t('预览结果'),'fill','h2'),test));
        const sheets=printActive()?btn(t('整批打印预览'),()=>send('previewSheets'),'print','primary sheets-preview'):null;
        if(sheets) {
            sheets.disabled=!!firstError || !!(read&&!bound(read));
            right.append(sheets);
        }
        if(files.length)right.append(sampleSelect());
        if(!trial){
            const message=!files.length?t('拖入 PDF 或点击「添加样本」。样本只用于预览。'):
                !configuredOutput?t('请添加并启用至少一个模块。'):
                read&&!bound(read)?t('先新建或选择识别配置，再测试这份 PDF。'):
                firstError ? errors[firstError] : t('点「预览一份」，查看处理结果和输出位置。');
            const graphic=el('div','preview-symbol',icon(sheets?'print':'eye'));
            const explain=sheets && !firstError?t('选择整批打印预览，查看这些 PDF 在纸上怎么排。'):message;
            const empty=el('div','trial-empty',graphic,el('h3','',sheets?t('仅预览，不会发送到打印机。'):t('先看效果，不保存文件')),el('p','hint',explain));
            const previewAction=sheets||test;
            if (!previewAction.disabled) {
                empty.tabIndex=0;
                empty.setAttribute('role','button');
                empty.onclick=()=>previewAction.click();
                empty.onkeydown=e=>{ if (['Enter',' '].includes(e.key)) { e.preventDefault(); previewAction.click(); } };
            }
            right.append(empty);
        } else {
            const result=el('div','trial-result');
            if(trial.issue) result.append(el('p','trial-warning',trial.issue));
            if(trial.name){
                result.append(el('div','new-name',text(paperOnly()?t('打印任务名称'):t('新文件名'),'hint'),el('b','',trial.name),
                    text(paperOnly()?t('只打印，不保存 PDF 副本。'):trial.folder||locationName(data.output),'hint')));
            }
            if(trial.image){
                const preview=el('img','sample-image');
                preview.alt=t('首页预览');
                preview.src='data:image/png;base64,'+trial.image;
                const imgWrap=el('div','thumb',preview);
                result.append(imgWrap);
                if(read && bound(read)) {
                    result.append(btn(t('调整识别区域'),()=>profileRequest('editProfile'),'eye','adjust'));
                }
            }
            for(const [k,v] of trial.values||[]){
                result.append(el('div','row trial-value',text(label(k),'hint'),text(v||'—','fill')));
            }
            right.append(result);
        }
        right.append(el('div','trial-note',icon('check'),
            el('span','hint',sheets?t('「预览一份」只看一份样本。拼印效果请看「整批打印预览」。'):
                t('只预览所选 PDF。拆分时只看第一份，不做整批查重。'))));
        start.replaceChildren(main,right);
    }

    function showRoute(id) {
        if (group() && folded.delete(group().id)) draw();
        select(id,true);
    }

    function branchFromReader(reader) {
        const route=newStep('classify');
        const tail=data.steps.slice(data.steps.indexOf(reader)+1);
        // A shared rename would prevent selecting a different name per type.
        // Expand just the simple profile preset on this explicit user action.
        if (tail[0]?.kind==='rename' && tail[0].use_profile &&
            (tail.length===1 || (tail.length===2 && tail[1].kind==='folder' && tail[1].pattern==='{类型}')) &&
            tail.every(s=>s.on && !s.conditional)) {
            for (const lane of route.branches)
                lane.steps=tail.map(s=>({...structuredClone(s),id:uid()}));
            data.steps.splice(data.steps.length-tail.length);
        }
        data.steps.push(route);
        changed(route.id);
        showRoute(route.id);
    }

    function fieldSummary(reader,index) {
        const overrides = reader.mapping[String(index)] || {};
        const keys = profiles[index].fields.map(f=>(own(overrides,f.key) && overrides[f.key].trim()) || f.key);
        return keys.length ? t('读取')+' · '+keys.join('、') : '';
    }

    function typeOverview(reader) {
        const route = group();
        const directlyLinked = route?.on && route.branches.every(typeRule);
        const list = el('div','type-overview');
        for (const [index,p] of profiles.entries()) {
            const links = route?.on ? typeRoutes(p.name) : [];
            const name = text(p.name,'fill','strong');
            const row = el('div','type-row');
            const top = el('div','row',name);
            if (links.length === 1) {
                const b = btn(links[0].name===p.name ? t('查看步骤') : links[0].name,
                    ()=>showRoute(links[0].id),null,'link');
                b.append(icon('next'));
                top.append(b);
            } else if (directlyLinked && !links.length) {
                top.append(text(t('其他情况'),'hint'));
            }
            row.append(top,text(keywords(p,profiles.length>1),'hint','div'));
            if (p.fields.length) {
                const fields = text(fieldSummary(reader,index),'hint','div');
                fields.id='type-fields-'+index;
                row.append(fields);
            }
            list.append(row);
        }
        panel.append(section(t('包含 {p0} 种单据').replace('{p0}',types.length)),
            hint(t('纸序会根据每份文件的首页自动匹配。无法确定时会请你核对。')),list);

        if (!route) {
            const at = data.steps.length;
            if (!placement('rename', data.steps, at)) {
                panel.append(btn(t('按配置重命名'),()=>{
                    const step=Object.assign(newStep('rename'),{use_profile:true});
                    data.steps.push(step);
                    changed(step.id);
                    showRoute(step.id);
                },'rename','wide'));
            }
            if (types.length > 1 && !placement('classify',data.steps,at)) {
                panel.append(btn(t('按单据类型添加分支'),()=>branchFromReader(reader),'classify','wide accent-light'),
                    hint(t('保留已有步骤，再为每种单据分别添加操作。')));
            }
        } else if (directlyLinked) {
            const missing = types.filter(name=>!typeRoutes(name).length);
            if (missing.length) {
                panel.append(btn(t('补上 {p0} 个缺少的分支').replace('{p0}',missing.length),()=>{
                    const names=new Set(route.branches.map(b=>b.name));
                    for (const type of missing) {
                        let title=type, n=2;
                        while(names.has(title))title=type+' ('+(n++)+')';
                        names.add(title);
                        route.branches.push(branch(title,type));
                    }
                    folded.delete(route.id);
                    changed(route.id);
                    showRoute(route.id);
                },'plus','wide'));
            }
        } else if (route.on) {
            panel.append(btn(t('查看分支条件'),()=>showRoute(route.id),'classify','wide'));
        }
    }

    function readPanel(s) {
        if (!s.on) {
            panel.append(hint(t('已停用')));
            return;
        }
        const oriented = ocrRotates(data.steps);
        panel.append(profileTools(s,true),
            oriented ? hint(t('已在「{p0}」开启自动转正。').replace('{p0}',names.ocr)) : choice(t('自动转正'),s,'rotate'));
        if (!bound(s)) {
            panel.append(hint(t('扫描页会自动识别，无需先添加「{p0}」。').replace('{p0}',names.ocr)));
            return;
        }
        typeOverview(s);
        profileButtons(panel,true);
        panel.append(hint(t('识别页码、DPI 和复核阈值可在「预览与调整 → 管理方案 → 方案设置」中修改。')));
        editingProfile = Math.min(editingProfile,profiles.length-1);
        const choices = Object.fromEntries(profiles.map((p,i)=>[i,p.name]));
        const mapping = el('details','mapping-extra');
        mapping.open=Boolean(panel.dataset.mapping);
        mapping.ontoggle=()=>{panel.dataset.mapping=mapping.open?'1':'';};
        mapping.append(el('summary','',t('高级设置') + ' · ' + t('映射字段')),
            selectBox(t('单据类型'),editingProfile,choices,v=>{editingProfile=Number(v);inspect(false);}),
            hint(t('左侧是原字段名，右侧可改成流程里统一使用的名称。留空沿用原名。')));
        const at = String(editingProfile);
        for (const f of profiles[editingProfile].fields) {
            const values = s.mapping[at] || {};
            const current = own(values,f.key) ? values[f.key] : '';
            const editor = input(f.key,current,(v,k)=>{
                const mapping = s.mapping[at] || {};
                s.mapping[at] = {...mapping,[f.key]:v};
                const fields = get('type-fields-'+at);
                if (fields) fields.title=fields.textContent=fieldSummary(s,at);
                changed(null,k);
            }, f.key);
            mapping.append(el('div','mapping',text(f.key + (f.required ? ' *' : '')),icon('arrow'),editor));
        }
        panel.append(mapping);
    }

    function dedupPanel(s) {
        panel.append(prompt(t('选择要对比的内容。只有所选信息都相同才会提示重复，文件会保留。')));
        const chips = el('div','tokens');
        for (const key of new Set([...available(s).filter(k=>k!=='序号'),...s.keys])) {
            const checked = s.keys.includes(key);
            const b = btn(label(key), () => changeField(s,'keys',checked?s.keys.filter(v=>v!==key):[...s.keys,key]),
                checked?'check':'plus');
            b.setAttribute('aria-pressed',checked);
            chips.append(b);
        }
        panel.append(chips);
    }

    function numeric(key) {
        if (key === '页数' || key === '序号') return true;
        const read = data.steps.find(s=>s.kind === 'read' && s.on);
        if (!read) return false;
        return profiles.some((p,i)=>p.fields.some(f=>{
            const mapping = read.mapping[i] || {};
            const output = own(mapping,f.key) ? mapping[f.key].trim() || f.key : f.key;
            return output === key && f.kind !== 'text';
        }));
    }

    function branchPanel(item) {
        const rule = typeRule(item);
        if (rule && types.length && !panel.advanced?.has(item.id)) {
            const choices = new Map(types.map(name=>[name,name]));
            const current = typeName(rule.value);
            if (!choices.has(current)) {
                choices.set(rule.value,rule.value);
                panel.append(prompt(t('新配置不含这种单据。请选择对应的类型，原有步骤会保留。')));
            }
            const pick=selectBox(t('识别为'),current,Object.fromEntries(choices),v=>{
                if (item.name===rule.value && !group().branches.some(b=>b!==item && b.name===v))
                    item.name=v;
                rule.value=v;
                changed();
            });
            panel.append(setting(t('识别为'),pick));
            if (typeRoutes(rule.value).length > 1)
                panel.append(hint(t('多个分支对应同一种单据，执行时需要手动选择。')));
            panel.append(btn(t('自定义判断条件'),()=>{
                panel.advanced ??= new Set();
                panel.advanced.add(item.id);
                inspect(false);
            },'setup','link'));
        } else {
            rulesPanel(item);
        }
    }

    function rulesPanel(s) {
        panel.append(options(t('判断条件'),s,'mode',{all:t('满足全部'), any:t('满足任一')}));
        for (const rule of s.rules) {
            const keys = new Set([...available(s),rule.key]);
            const field = selectBox(t('字段名称'),rule.key,Object.fromEntries([...keys].map(k=>[k,label(k)])),k=>{
                rule.key = k;
                rule.op = 'eq';
                rule.value = k === '类型' && profiles.length ? profiles[0].name : '';
                changed();
            });
            const opts = numeric(rule.key) ? ['eq','neq','gt','gte','lt','lte','filled','empty']
                : ['eq','neq','contains','filled','empty'];
            const op = selectBox(t('判断条件'),rule.op,Object.fromEntries(opts.map(k=>[k,operators[k]])),
                v=>changeField(rule,'op',v));
            const box = el('div','rule',field,op);
            if (['empty','filled'].includes(rule.op)) {
                op.classList.add('wide-op');
            } else if (rule.key === '类型' && ['eq','neq'].includes(rule.op) && profiles.length) {
                const values = new Set([...types,rule.value]);
                box.append(selectBox(t('条件值'),rule.value,Object.fromEntries([...values].map(v=>[v,v])),
                    v=>changeField(rule,'value',v)));
            } else box.append(edit(t('条件值'),rule,'value'));
            box.append(tool(t('删除条件'),'x',()=>changeField(s,'rules',s.rules.filter(r=>r!==rule))));
            panel.append(box);
        }
        panel.append(btn(t('添加条件'),()=>changeField(s,'rules',[...s.rules,pageRule()]),'plus','add'));
    }

    function shortcuts(items) {
        for (const item of items) {
            const {kind} = locate(item.id);
            const go = btn(title(item,kind),()=>showRoute(item.id),null,'shortcut');
            go.append(text(summary(item,kind),'hint fill'),icon('next'));
            panel.append(go);
        }
    }

    function actionPanel(s) {
        if (s.kind === 'affix') {
            panel.append(options(t('位置'),s,'side',affixPositions()));
        }
        const reader=activeRead();
        const scope=locate(s.id).scope;
        const upstream=reader && data.steps.indexOf(reader)<data.steps.indexOf(scope===data?s:group());
        if (s.kind === 'rename' && (upstream || s.use_profile)) {
            panel.append(choice(nameFormat(),s,'use_profile'));
        }
        if(s.kind==='rename' && !upstream && !s.use_profile)
            panel.append(hint(t('可以直接用原文件名和序号。要用单据上的日期、编号等，请在前面加「{p0}」。')
                .replace('{p0}',names.read)));
        if (s.use_profile) {
            for (const p of profilesFor(s)) {
                panel.append(section(p.name),text(p.pattern,'format hint'));
            }
            if (bound(activeRead())) {
                panel.append(btn(t('预览与调整'),()=>profileRequest('editProfile'),'eye','wide'));
            }
        } else {
            customFormat(s);
        }
        panel.append(el('hr',''),choice(t('仅在满足条件时执行'),s,'conditional'));
        if (s.conditional) rulesPanel(s);
    }

    function formatControls(s, tools) {
        // The original pattern stays authoritative. Only swap complete tokens;
        // never remove literal prefixes or suffixes when reordering fields.
        tools.replaceChildren();
        const token=/\{[^{}]+\}/g;
        const matches=[...s.pattern.matchAll(token)];
        const fields=matches.map(m=>m[0]);
        const moveField=(from,to)=>{
            if(from===to || to<0 || to>=fields.length)return;
            const sorted=fields.slice();
            sorted.splice(to,0,sorted.splice(from,1)[0]);
            let i=0;
            changeField(s,'pattern',s.pattern.replace(token,()=>sorted[i++]));
        };
        if(fields.length>1) {
            let from=-1;
            fields.forEach((field,i)=>{
                const up=tool(t('上移'), 'up',()=>moveField(i,i-1));
                const down=tool(t('下移'),'down',()=>moveField(i,i+1));
                up.disabled=!i;
                down.disabled=i===fields.length-1;
                const row=el('div','row field-row',icon('grip'),text(patternText(field,s).slice(1,-1),'fill'),up,down);
                row.draggable=true;
                row.ondragstart=e=>{from=i;e.dataTransfer.effectAllowed='move';e.dataTransfer.setData('text/plain',field);};
                row.ondragover=e=>{
                    if(from<0)return;
                    e.preventDefault();e.stopPropagation();row.classList.add('over');
                };
                row.ondragleave=()=>row.classList.remove('over');
                row.ondragend=()=>{from=-1;};
                row.ondrop=e=>{
                    if(from<0)return;
                    e.preventDefault();e.stopPropagation();row.classList.remove('over');moveField(from,i);
                };
                tools.append(row);
            });
            const gaps=matches.slice(1).map((m,i)=>s.pattern.slice(matches[i].index+fields[i].length,m.index));
            if(gaps.every(g=>g===gaps[0]) && !/[\p{L}\p{N}]/u.test(gaps[0])){
                const separator=el('input','');
                separator.value=gaps[0];
                separator.setAttribute('aria-label',t('分隔符'));
                separator.placeholder=t('无');
                const apply=btn(t('应用'),()=>{
                    if(/[\\/:*?"<>|{}\u0000-\u001f]/.test(separator.value)){
                        notice(t('分隔符不能包含路径符号、花括号或文件名禁用字符。'));return;
                    }
                    const last=matches[matches.length-1];
                    changeField(s,'pattern',s.pattern.slice(0,matches[0].index)+fields.join(separator.value)+
                        s.pattern.slice(last.index+last[0].length));
                });
                separator.onkeydown=e=>{if(e.key==='Enter'&&!e.isComposing){e.preventDefault();apply.click();}};
                tools.append(el('div','row',text(t('分隔符'),'caption'),separator,apply));
            }
        }
        if(fields.includes('{序号}')) {
            tools.append(el('div','setting-pair',numbers(t('起始编号'),s,'start',9),
                numbers(t('最少位数'),s,'digits',1)));
            const split=data.steps.find(x=>x.kind==='split' && x.on);
            const scope=locate(s.id)?.scope;
            if(split && data.steps.indexOf(split)<data.steps.indexOf(scope===data?s:group()))
                tools.append(choice(t('每个原文件重新编号'),s,'restart'));
        }
    }

    function customFormat(s) {
        const folder = s.kind === 'folder';
        const caption = folder ? t('子文件夹名称') : s.kind === 'affix' ? t('要加的内容') : t('文件名格式');
        const tools=el('div','format-tools');
        const entry = input(caption,patternText(s.pattern,s),(v,k)=>{
            changeField(s,'pattern',patternText(v,s,true),k);
            formatControls(s,tools);
        });
        formatControls(s,tools);
        const tokens = el('div','tokens');
        for (const key of available(s)) {
            const token = patternText('{' + key + '}',s);
            tokens.append(btn(token.slice(1,-1),()=>{
                entry.setRangeText(token,entry.selectionStart,entry.selectionEnd,'end');
                entry.focus();
                entry.dispatchEvent(new Event('input'));
            },'plus'));
        }
        panel.append(setting(caption,entry,folder ?
            t('直接填名称，或插入字段。每加一次这个步骤，就多一层文件夹。') : null),
            tools,section(t('插入字段')),tokens);
        if (folder && available(s).includes('类型') && profilesFor(s).length) {
            const examples=profilesFor(s).map(p=>p.name).join(' / ');
            panel.append(text(patternText('{类型}',s)+'  →  '+examples,'hint','p'));
        } else if (folder) {
            const example = t('银行回单'), root = 'D:\\PDF';
            panel.append(prompt(t('例如，输出文件夹选 {p0}，拆分「{p1}」时用 {p2}，各份 PDF 就会存到 {p3}。')
                .replace('{p0}',root).replace('{p1}',example+'.pdf')
                .replace('{p2}',patternText('{原文件名}',s)).replace('{p3}',root+'\\'+example)));
        }
        if (s.kind === 'affix') panel.append(hint(t('如果还要重命名，请先重命名，再加字。')));
    }

    function inspect(reset) {
        const {item,kind,list}=locate(selected);
        const top=panel.scrollTop;
        const contents=kind==='input' ?
            [el('div','tile',icon('modules')),text(t('模块库'),'fill','h2')] :
            [el('div','tile '+kind,icon(kind==='output' && printActive()?'print':kind)),
             text(kind==='output'?t('输出方式'):['classify','compress'].includes(kind) ? title(item) : names[kind],'fill','h2')];
        if (item.kind && !skippedStep(kind)) contents.push(toggle(t('启用'),item.on,v=>changeField(item,'on',v)));
        heading.replaceChildren(...contents);
        const warning = el('div','error prompt');
        warning.id = 'step-error';
        warning.setAttribute('role','status');
        panel.replaceChildren(warning);
        if (kind === 'input') inputPanel();
        if (skippedStep(kind)) panel.append(prompt(skippedStep(kind)),
            btn(t('输出设置'),()=>select('output',true),'setup','link'));
        if (specs[kind]?.editor === 'split') splitPanel(item);
        if (specs[kind]?.editor === 'ocr') ocrPanel(item);
        if (specs[kind]?.editor === 'compress') compressionPanel(item);
        if (kind === 'output') outputPanel(item);
        if (specs[kind]?.editor === 'fields') readPanel(item);
        if (specs[kind]?.editor === 'dedup') dedupPanel(item);
        if (specs[kind]?.editor === 'pattern') actionPanel(item);
        if (kind === 'classify') {
            if (archivePending()) {
                panel.append(hint(t('选好配置后，这里会显示每种单据的处理步骤。')),
                    btn(t('选择 OCR 配置'),()=>send('chooseProfile'),'folder','wide primary'));
            } else {
                panel.append(options(t('同时符合多个分支时'),item,'on_multiple',
                    {review:t('请我核对'),first:t('使用第一个匹配的分支')}));
                shortcuts(lanes());
                panel.append(btn(t('增加分支'),addBranch,'plus','add'));
            }
        }
        if (kind === 'branch' || kind === 'other') {
            if (kind === 'branch') {
                panel.append(setting(t('分支名称'),edit(t('分支名称'),item,'name')));
                branchPanel(item);
            } else panel.append(choice(t('未匹配时请我核对'),item,'review'));
            panel.append(el('hr',''),section(t('分支步骤')));
            shortcuts(item.steps);
            panel.append(slot(item.steps,item.steps.length,true),
                prompt(t('修正字段后重新分类，所有分支共用同一个输出根目录。')));
        }
        bar.replaceChildren();
        if (list) {
            for (const [name,fn,glyph,enabled=true] of toolsFor(item.id,bar)) {
                const b = tool(name,glyph,fn);
                b.disabled = !enabled;
                if (glyph==='trash') b.classList.add('danger');
                bar.append(b);
            }
        }
        bar.append(el('div','fill'));
        if(kind!=='input'){
            const library=btn(t('模块库'),()=>select('input',true),'modules','catalogue-link');
            library.setAttribute('aria-label',t('模块库'));
            bar.append(library);
        }
        bar.append(btn(t('测试预览'),()=>showMode(false),'eye'));
        updateSummaries();
        panel.scrollTop=reset?0:top;
    }

    function targetAt(e) {
        const at = e.target.closest('.slot,.add,[data-id]');
        if (!at) return null;
        if (at.dropPosition) return {at,...at.dropPosition};
        if (!at.dataset.id) return null;
        const {item,kind,list}=locate(at.dataset.id);
        if (kind==='branch' || kind==='other') return {at,list:item.steps,index:item.steps.length};
        if (!list) return null;
        const rect = at.getBoundingClientRect();
        const after = e.clientY>=rect.top+rect.height/2;
        return {at,list,index:list.indexOf(item)+(after?1:0)};
    }

    function clearDrop() {
        hoverTarget?.classList.remove('target');
        hoverTarget=null;
    }

    function stopDrag() {
        clearDrop();
        cards.get(dragged)?.classList.remove('dragging');
        dragged=null;
    }

    sequence.addEventListener('dragstart',e=>{
        const card=e.target.closest('[draggable=true]');
        if (!card) return;
        dragged=card.dataset.id;
        e.dataTransfer.effectAllowed='move';
        e.dataTransfer.setData('application/x-zhixu-step',dragged);
        card.classList.add('dragging');
        closeMenu();
    });
    document.addEventListener('dragover',e=>{
        e.preventDefault();
        if (runner && (runner.busy || runner.problem)) { e.dataTransfer.dropEffect='none'; return; }
        clearDrop();
        if (!dragged) {
            if (e.dataTransfer.types.includes('Files')) {
                e.dataTransfer.dropEffect='copy';
                get('drop-cover').hidden=false;
            }
            return;
        }
        const target=targetAt(e);
        if (!target || (target.list !== data.steps && !actions.includes(locate(dragged).kind))) return;
        e.dataTransfer.dropEffect='move';
        hoverTarget=target.at;
        hoverTarget.classList.add('target');
    });
    document.addEventListener('dragleave',e=>{
        if (!e.relatedTarget) get('drop-cover').hidden=true;
    });
    document.addEventListener('drop',e=>{
        e.preventDefault();
        get('drop-cover').hidden=true;
        if (runner && (runner.busy || runner.problem)) return;
        if (!dragged) {
            const dropped=Array.from(e.dataTransfer.files);
            if (!e.isTrusted || !dropped.length || dropped.some(file=>!/[.]pdf$/i.test(file.name))) {
                notice(t('请只拖入 PDF 文件。'));
                return;
            }
            try {
                host.postMessageWithAdditionalObjects('pdf-drop',dropped);
            } catch (_) {
                notice(t('拖入失败，请点击选择 PDF。'));
            }
            return;
        }
        const target=targetAt(e), item=locate(dragged).item;
        stopDrag();
        if (target) move(item,target.list,target.index);
    });
    document.addEventListener('dragend',stopDrag);

    document.addEventListener('keydown',e=>{
        if (e.isComposing || !data) return;
        if (entry) {
            if (e.key==='Escape' && !e.target.matches('select')) entryAction(entry.saved?'done':'exit');
            if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase()==='s') {
                e.preventDefault();
                get('start').querySelector('.quick-foot .primary:enabled')?.click();
            }
            return;
        }
        if (!popup.hidden) {
            if (e.key==='Escape') {
                e.preventDefault();
                closeMenu();
                menuSource?.focus();
            }
            if (['ArrowUp','ArrowDown'].includes(e.key)) {
                e.preventDefault();
                const enabled=[...popup.querySelectorAll('button:enabled')];
                const i=enabled.indexOf(e.target)+(e.key==='ArrowUp'?-1:1);
                enabled[(i+enabled.length)%enabled.length]?.focus();
            }
            return;
        }
        if ((e.ctrlKey||e.metaKey) && !e.altKey) {
            const k=e.key.toLowerCase();
            if (k==='s') {
                e.preventDefault();
                send('save');
                return;
            }
            if (e.target.matches('input,select')) return;
            if (k==='y'||k==='z') {
                e.preventDefault();
                send(k==='y'||e.shiftKey?'redo':'undo');
            }
            return;
        }
        if (e.target.matches('input,select,button')) return;
        const id=e.target.dataset.id;
        if (!id) return;
        const {item,list}=locate(id);
        if (e.altKey && list && ['ArrowUp','ArrowDown'].includes(e.key)) {
            e.preventDefault();
            move(item,list,list.indexOf(item)+(e.key==='ArrowUp'?-1:2));
        } else if (['Enter',' '].includes(e.key)) {
            e.preventDefault();
            select(id);
            panel.querySelector('input,select,button')?.focus();
        } else if (list && (e.key==='ContextMenu' || (e.shiftKey && e.key==='F10'))) {
            e.preventDefault();
            stepMenu(e.target,id);
        }
    });
    document.addEventListener('pointerdown',e=>{if (!popup.contains(e.target)) closeMenu();});
    document.addEventListener('focusin',e=>{if (!popup.hidden&&!popup.contains(e.target)) closeMenu();});
    canvas.addEventListener('scroll',closeMenu);
    panel.addEventListener('scroll',closeMenu);
    window.addEventListener('resize',closeMenu);

    let jobClock;
    function renderProgress(msg) {
        const meter = get('job-meter');
        if (!meter) return;
        if (msg.total > 0) {
            meter.max = msg.total;
            meter.value = Math.min(msg.total,Math.max(0,msg.current));
        } else meter.removeAttribute('value');
        const stage = get('job-stage'), file = get('job-file'), amount = get('job-count');
        if(stage.title!==msg.stage)stage.textContent = stage.title = msg.stage;
        if(file.title!==msg.filename)file.textContent = file.title = msg.filename;
        amount.textContent = msg.total > 0 ? t('已完成 {p0} / {p1}')
            .replace('{p0}',msg.current).replace('{p1}',msg.total) : '';
    }

    function renderRunner(msg) {
        clearInterval(jobClock);
        runner=msg;
        revision=msg.revision;
        applyLocale(msg);
        for(const id of ['editor','run','modes','start','drop-cover']) get(id).hidden=true;
        const printing=msg.destination==='print'||msg.destination==='both';
        const onlyPrint=msg.destination==='print';
        get('drop-cover').textContent=onlyPrint?t('打印预览'):t('松开鼠标，立即执行并保存副本');
        const pane=get('runner');
        pane.hidden=false;
        const head=el('header','row job-header',el('span','tile',icon('play')));
        const select=selectBox(t('我的工作流'),msg.index,
            Object.fromEntries(msg.choices.map((name,i)=>[i,name])),
            value=>send('selectFlow',{index:Number(value)}));
        select.disabled=msg.busy;
        head.append(msg.choices.length>1 && !msg.busy ? select : text(msg.choices[msg.index],'fill','h2'));
        if (msg.canCreate && !msg.busy && !msg.approval) head.append(
            btn(t('新建流程'),()=>send('newFlow'),'plus','link'));
        if(!msg.busy) head.append(btn(msg.editing?t('返回编排'):
            msg.ocr && !msg.problem?t('改名和拆分设置'):t('编排步骤'),()=>send('editFlow'),'setup','link'));
        const route=msg.steps.map(s=>{
            if(s.kind==='compress') return s.profile_mode==='target'?title(s):title(s)+' · '+summary(s,s.kind);
            if(s.kind==='folder' && s.folder) return t('保存到「{p0}」').replace('{p0}',()=>s.folder);
            if(s.kind==='split') return s.mode==='count'?t('每 {p0} 页一份').replace('{p0}',s.n):
                s.mode==='range'?s.range:inputModes[s.mode];
            return rotatesHere(s, msg.steps) ? t('自动转正')+' · '+names[s.kind] : names[s.kind];
        });
        if(printing)route.push(destinationsForFile()[msg.destination]+' · '+printSummary(msg.printing));
        const summaryBar=text(route.join('  →  '),'job-route hint','p');
        const center=el('section','job-center');
        const act=(name,action,glyph,style='primary')=>btn(name,()=>send(action),glyph,style);
        const mark=glyph=>el('div','job-symbol',icon(glyph));
        if(msg.problem) {
            center.append(mark('setup'),el('h2','',t('请检查流程设置')),hint(msg.problem),
                          act(t('编排步骤'),'editFlow','setup'));
        } else if(msg.approval) {
            const info=msg.approval;
            center.classList.add('job-approval');
            const filenames=el('div','job-files');
            for(const name of info.names) filenames.append(text(name,'','div'));
            if(info.count>info.names.length)filenames.append(hint(t('共 {p0} 份').replace('{p0}',info.count)));
            const automatic=el('input','');
            automatic.type='checkbox';
            center.append(el('h2','',t('处理完成，等待保存')),
                hint(t('此流程设置为保存前确认。文件已处理好，尚未写入输出文件夹。')));
            if(info.summary)center.append(hint(info.summary));
            center.append(filenames);
            if(info.canRemember)center.append(el('label','job-auto',automatic,
                el('span','',t('以后自动保存，只在有问题时提醒我'))));
            const save=btn(t('保存 {p0} 份副本').replace('{p0}',info.count),b=>{
                b.disabled=true;
                send('saveCopies',{automatic:info.canRemember && automatic.checked});
            },'check','primary');
            center.append(el('div','row job-actions',act(t('取消'),'cancelSave',null,''),save));
        } else if(msg.busy) {
            const stage=text(t('正在准备…'),'','h2'), file=text('','hint'), amount=el('span','hint');
            stage.id='job-stage'; file.id='job-file'; amount.id='job-count';
            stage.setAttribute('role','status');
            const meter=el('progress',''); meter.id='job-meter';
            meter.setAttribute('aria-label',t('处理进度'));
            const stop=btn(t('取消'),b=>{ b.disabled=true; send('stop'); },'x');
            const elapsed=el('span','hint job-time','00:00'), started=performance.now();
            jobClock=setInterval(()=>{
                const seconds=Math.floor((performance.now()-started)/1000);
                elapsed.textContent=[Math.floor(seconds/60),seconds%60].map(v=>String(v).padStart(2,'0')).join(':');
            },1000);
            center.classList.add('job-working');
            center.append(el('div','row job-stage',stage,elapsed),file,
                el('div','row job-progress',meter,amount),
                el('div','row job-controls',hint(t('正在后台处理，可以继续阅读 PDF。')),stop));
        } else if(msg.outcome) {
            const out=msg.outcome;
            center.classList.add('job-result');
            if(!out.ok)center.classList.add('attention');
            const result=el('h2','',out.message);
            result.setAttribute('role','status');
            center.append(mark(out.ok?'check':'input'),result);
            if(out.summary)center.append(hint(out.summary));
            if(out.issues?.length) {
                const failures=el('div','job-files job-issues');
                failures.setAttribute('role','region');
                failures.setAttribute('aria-label',t('未保存的文件'));
                failures.tabIndex=0;
                for(const [name,reason] of out.issues) {
                    failures.append(el('div','',text(name,'','strong'),hint(reason)));
                }
                center.append(failures);
            }
            if(out.names.length) {
                const namesList=el('div','job-files job-saved');
                out.names.forEach((name,i)=>{
                    const size=out.sizes?.[i];
                    const locate=btn(name,()=>send('locate',{index:i}),null,'link fill');
                    locate.title=t('定位文件')+' · '+name;
                    locate.setAttribute('aria-label',locate.title);
                    namesList.append(el('div','row',locate,size && text(size,'job-bytes')));
                });
                if(out.saved>out.names.length)namesList.append(hint(t('共 {p0} 份').replace('{p0}',out.saved)));
                center.append(namesList);
            }
            if(out.duplicates)center.append(hint(t('重复的文件已忽略。')));
            if(out.warnings.length){
                const notes=el('details','job-notes',el('summary','',t('处理说明')));
                for(const warning of out.warnings)notes.append(hint(warning));
                center.append(notes);
            }
            const next=el('div','row job-actions');
            if(out.retry)next.append(act(t('重试未完成项')+' ('+out.retry+')','retryFailed'));
            if(out.saved)next.append(act(out.listResults?t('查看结果'):t('打开输出文件夹'),'showFolder','folder',out.retry?'':'primary'));
            next.append(act(t('继续添加 PDF'),'chooseBatch','plus',out.saved||out.retry?'':'primary'));
            center.append(next);
            if(!out.retry)center.append(hint(t('也可以直接拖入下一批 PDF。')));
        } else {
            center.classList.add('job-drop');
            const instruction=msg.independent ? t('可以一次拖入多份 PDF。每份单独保存，原文件保留。') :
                t('自动保存副本，原文件保留。遇到问题才会停下。');
            center.append(mark(printing?'print':'input'),el('h1','',onlyPrint?t('拖入 PDF，预览后打印'):t('拖入 PDF 立即执行')),
                hint(printing?(onlyPrint?t('只打印，不保存 PDF 副本。'):t('保存全部副本后，再打开打印预览。')):
                    msg.review?t('处理完先看文件名和保存位置，再一次保存整批。'):instruction));
            if(msg.count) {
                const fileLabel=msg.count===1?msg.current:t('已选 {p0} 个文件').replace('{p0}',msg.count);
                center.append(text(fileLabel,'job-current'));
            }
            const actions=el('div','row job-actions');
            if(msg.count)actions.append(act(msg.count===1?t('执行此文件'):t('执行所选文件'),'useCurrent','play'));
            actions.append(act(t('选择 PDF…'),'chooseBatch','plus',msg.count?'':'primary'));
            center.append(actions);
        }
        const location=msg.folder||t('首个 PDF 旁的「工作流输出」文件夹');
        const foot=el('footer','row job-footer',icon('folder'));
        if(onlyPrint)foot.replaceChildren(icon('print'),text(t('打印机'),'hint'),text(msg.printing.printer||t('打印时选择'),'fill'));
        else {
            foot.append(text(t('保存到'),'hint'),text(location,'fill'));
            if(!msg.busy && !msg.problem && !msg.editing && !msg.ocr)
                foot.append(act(t('输出设置'),'editOutput','setup','link'));
        }
        pane.replaceChildren(head,summaryBar,center,foot);
    }

    host.addEventListener('message',e=>{
        const msg=e.data;
        if(msg.event==='badDrop') { notice(t('拖入失败，请点击选择 PDF。')); return; }
        if(msg.event==='runner') { renderRunner(msg); return; }
        if(runner) {
            if(msg.event==='runProgress' && msg.revision===revision && runner.busy) renderProgress(msg);
            return;
        }
        if(entry && !['reset','flush'].includes(msg.event)) return;
        if (msg.event==='files' && msg.revision===revision) {
            files=msg.files; sample=msg.sample; trial=null;
            updateSummaries();
            if (editing) inspect(false); else renderRun();
            return;
        }
        if (msg.event==='trial' && msg.revision===revision && msg.sample===sample) {
            trial=msg;
            showMode(false);
            return;
        }
        if (msg.event === 'flush' && revision === msg.revision) {
            send('flushed', {request:msg.request, data, selected});
            return;
        }
        if (msg.event==='reset') {
            const switched = !data || msg.data.name!==data.name;
            data=msg.data;
            printerPapers=msg.papers||{};
            files=msg.files||[]; sample=msg.sample||0; trial=null;
            revision=msg.revision;
            errors=msg.errors||{};
            profiles=msg.profiles||[];
            types=msg.types || [...new Set(profiles.map(p=>p.name))];
            typeAliases=msg.typeAliases||{};
            panel.advanced?.clear();
            fields=msg.fields||{};
            editingProfile=0;
            folded.clear();
            applyLocale(msg);
            const focused=document.activeElement?.id;
            entry=msg.entry;
            get('drop-cover').textContent=entry ? (entry.names?.length ?
                t('松开鼠标，用这些 PDF 试读当前配置') : t('选 PDF，框出文字')) : t('松开鼠标添加测试样本');
            get('start').hidden=!entry;
            get('modes').hidden=!!entry;
            get('drop-cover').hidden=true;
            if(entry) {
                closeMenu();
                get('run').hidden=get('editor').hidden=true;
                renderEntry();
                if(focused==='entry-picker') get('entry-picker')?.focus();
                return;
            }
            selected=locate(msg.selected) ? msg.selected : activeRead()?.id || data.steps[0]?.id || (printActive()?'output':'input');
            draw();
            inspect(true);
            if (!data.steps.length && !manual && !printActive()) {
                editing=true;
                welcome(msg.templates || []);
                return;
            }
            if (data.steps.length) manual=false;
            showMode((!data.steps.length && !printActive()) || (!msg.processing && (msg.opened || switched || editing)));
        }
        if (msg.event==='feedback' && msg.revision===revision) {
            typeAliases=msg.typeAliases||{};
            const previous=fields[selected];
            fields=msg.fields||{};
            errors=msg.errors||{};
            updateSummaries();
            if(!editing) renderRun();
            if (!panel.contains(document.activeElement) &&
                JSON.stringify(previous)!==JSON.stringify(fields[selected])) inspect(false);
        }
    });
    send('ready');
})();
