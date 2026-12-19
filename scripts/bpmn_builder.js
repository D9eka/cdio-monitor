/**
 * Построитель BPMN 2.0 диаграмм для системы «Монитор» напрямую через официальный
 * движок bpmn.io (bpmn-js BpmnModeler Modeling API).
 *
 * Все элементы, пулы, дорожки, события, шлюзы, хранилища и связи создаются через
 * modeling.createShape / modeling.splitLane / modeling.connect / modeling.updateLabel,
 * а раскладку стрелок (BpmnLayouter), проверку правил (BpmnRules) и итоговый XML/SVG
 * генерирует сам движок bpmn.io.
 */

(function (global) {
  'use strict';

  const COLORS = {
    start: { fill: '#e8f5e9', stroke: '#2e7d32' },
    end: { fill: '#ffebee', stroke: '#c62828' },
    gateway: { fill: '#fff8e1', stroke: '#ef6c00' },
    userTask: { fill: '#e3f2fd', stroke: '#1565c0' },
    serviceTask: { fill: '#f3f6fc', stroke: '#283593' },
    subProcess: { fill: '#ede7f6', stroke: '#4527a0' },
    dataStore: { fill: '#e0f2f1', stroke: '#00695c' },
    externalPool: { fill: '#f5f7fa', stroke: '#455a64' },
    mainPool: { fill: '#ffffff', stroke: '#263238' },
    userPool: { fill: '#f4f9ff', stroke: '#1565c0' },
    stewardPool: { fill: '#f9f5ff', stroke: '#4527a0' },
  };

  function defaultColorFor(node) {
    if (node.color) return node.color;
    if (node.type.endsWith('StartEvent')) return COLORS.start;
    if (node.type.endsWith('EndEvent')) return COLORS.end;
    if (node.type.includes('Gateway')) return COLORS.gateway;
    if (node.type === 'bpmn:UserTask') return COLORS.userTask;
    if (node.type === 'bpmn:SubProcess') return COLORS.subProcess;
    if (node.type === 'bpmn:DataStoreReference') return COLORS.dataStore;
    return COLORS.serviceTask;
  }

  function defaultSizeFor(node) {
    if (node.width && node.height) return { width: node.width, height: node.height };
    if (node.type.includes('Event')) return { width: 36, height: 36 };
    if (node.type.includes('Gateway')) return { width: 50, height: 50 };
    if (node.type === 'bpmn:DataStoreReference') return { width: 50, height: 50 };
    if (node.type === 'bpmn:SubProcess') return { width: 152, height: 86 };
    return { width: 146, height: 82 };
  }

  function anchorOf(el, side) {
    const cx = Math.round(el.x + el.width / 2);
    const cy = Math.round(el.y + el.height / 2);
    if (side === 'left') return { x: Math.round(el.x), y: cy };
    if (side === 'right') return { x: Math.round(el.x + el.width), y: cy };
    if (side === 'top') return { x: cx, y: Math.round(el.y) };
    if (side === 'bottom') return { x: cx, y: Math.round(el.y + el.height) };
    return { x: cx, y: cy };
  }

  async function buildDiagram(modeler, spec) {
    await modeler.createDiagram();

    const modeling = modeler.get('modeling');
    const elementFactory = modeler.get('elementFactory');
    const elementRegistry = modeler.get('elementRegistry');
    const canvas = modeler.get('canvas');

    // Удаляем стартовое пустое событие из шаблона createDiagram
    const initialStart = elementRegistry.get('StartEvent_1');
    if (initialStart) {
      modeling.removeElements([initialStart]);
    }

    const elements = {};
    const pools = {};
    const lanesMap = {};

    // 1. Создаём пулы (Participants) и дорожки (Lanes) через Modeling API bpmn.io
    for (const p of spec.pools) {
      const root = canvas.getRootElement();
      const participantShape = elementFactory.createParticipantShape({
        type: 'bpmn:Participant',
        isExpanded: p.collapsed ? false : true,
        width: p.width,
        height: p.height,
      });
      const cx = p.x + p.width / 2;
      const cy = p.y + p.height / 2;
      const participant = modeling.createShape(participantShape, { x: cx, y: cy }, root);
      modeling.updateLabel(participant, p.name);
      if (p.color) {
        modeling.setColor([participant], p.color);
      }
      pools[p.id] = participant;
      elements[p.id] = participant;

      if (p.lanes && p.lanes.length > 0) {
        if (p.lanes.length > 1) {
          modeling.splitLane(participant, p.lanes.length);
        } else {
          modeling.splitLane(participant, 1);
        }
        const createdLanes = (participant.children || [])
          .filter((c) => c.type === 'bpmn:Lane')
          .sort((a, b) => a.y - b.y);
        p.lanes.forEach((laneSpec, idx) => {
          const lane = createdLanes[idx];
          if (!lane) return;
          modeling.updateLabel(lane, laneSpec.name);
          lanesMap[laneSpec.id] = lane;
        });
      }
    }

    // 2. Создаём узлы (события, задачи, подпроцессы, шлюзы, хранилища) внутри пулов/дорожек
    const colStart = spec.colStart ?? 215;
    const colStep = spec.colStep ?? 195;

    for (const n of spec.nodes) {
      const parent = n.lane ? lanesMap[n.lane] : pools[n.pool];
      if (!parent) {
        throw new Error(`Не найден родительский пул/дорожка для узла ${n.id}`);
      }
      const size = defaultSizeFor(n);
      const attrs = {
        type: n.type,
        width: size.width,
        height: size.height,
      };
      if (n.eventDefinitionType) {
        attrs.eventDefinitionType = n.eventDefinitionType;
      }
      if (n.type === 'bpmn:SubProcess') {
        attrs.isExpanded = false;
      }
      const shape = elementFactory.createShape(attrs);

      const x = n.x !== undefined ? n.x : Math.round(colStart + n.col * colStep);
      const y =
        n.y !== undefined
          ? n.y
          : Math.round(parent.y + parent.height / 2 + (n.dy || 0));

      const created = modeling.createShape(shape, { x, y }, parent);
      if (n.name) {
        modeling.updateLabel(created, n.name);
      }
      const color = defaultColorFor(n);
      if (color) {
        modeling.setColor([created], color);
      }
      if (n.labelOffset && created.label) {
        modeling.moveElements([created.label], {
          x: n.labelOffset.x || 0,
          y: n.labelOffset.y || 0,
        });
      }
      elements[n.id] = created;
    }

    // 3. Соединяем элементы через modeling.connect (bpmn.io сам выбирает SequenceFlow / MessageFlow / DataAssociation)
    for (const edge of spec.edges) {
      const src = elements[edge.from];
      const dst = elements[edge.to];
      if (!src || !dst) {
        throw new Error(`Не найден узел для связи ${edge.from} -> ${edge.to}`);
      }
      const conn = modeling.connect(src, dst);
      if (!conn) {
        throw new Error(`bpmn.io BpmnRules запретил связь ${edge.from} (${src.type}) -> ${edge.to} (${dst.type})`);
      }
      if (edge.waypoints) {
        const pts = edge.waypoints(src, dst, anchorOf);
        modeling.updateWaypoints(conn, pts);
      }
      if (edge.label) {
        modeling.updateLabel(conn, edge.label);
        if (edge.labelOffset && conn.label) {
          modeling.moveElements([conn.label], {
            x: edge.labelOffset.x || 0,
            y: edge.labelOffset.y || 0,
          });
        }
      }
    }

    const { xml } = await modeler.saveXML({ format: true });
    // Контрольный повторный импорт — проверяем 0 предупреждений bpmn-moddle / bpmn-js
    const importResult = await modeler.importXML(xml);
    const warnings = (importResult && importResult.warnings) || [];
    canvas.zoom('fit-viewport', 'auto');
    const { svg } = await modeler.saveSVG();

    return { xml, svg, warnings };
  }

  // --- Спецификации 5 основных процессов системы «Монитор» ---

  const DIAGRAMS = [
    // =========================================================================
    // 00. Обзорная схема: сквозная кооперация всех подсистем «Монитора»
    // =========================================================================
    {
      id: '00_overview',
      title: '00. Сквозные процессы системы «Монитор»',
      description:
        'Обзорная BPMN 2.0 Collaboration-диаграмма: взаимодействие студента, личного ИИ-агента «Монитор» (сбор источников и материалов к парам, локальная обработка, база знаний и наставник), учебных каналов и локального GPU-контура (CUDA, LM Studio / Ollama, bge-m3).',
      colStart: 250,
      colStep: 210,
      pools: [
        {
          id: 'p_monitor',
          name: 'Система «Монитор»',
          x: 100,
          y: 165,
          width: 1260,
          height: 540,
          color: COLORS.mainPool,
          lanes: [
            { id: 'l_collect', name: 'Сбор и сессии' },
            { id: 'l_process', name: 'Обработка и знания' },
            { id: 'l_web', name: 'Сайт, группа и ИИ-агент' },
          ],
        },
        {
          id: 'p_user',
          name: 'Студент / Староста (Веб-интерфейс и чат /chat)',
          x: 100,
          y: 40,
          width: 1260,
          height: 68,
          collapsed: true,
          color: COLORS.userPool,
        },
        {
          id: 'p_external',
          name: 'Учебные каналы и материалы к парам (УрФУ eLearn/ЛК, Telegram, VK, Я.Диск, ссылки)',
          x: 100,
          y: 765,
          width: 610,
          height: 68,
          collapsed: true,
          color: COLORS.externalPool,
        },
        {
          id: 'p_compute',
          name: 'Локальный GPU и LLM (CUDA / NVENC, LM Studio / Ollama, bge-m3)',
          x: 750,
          y: 765,
          width: 610,
          height: 68,
          collapsed: true,
          color: COLORS.externalPool,
        },
      ],
      nodes: [
        // Lane 0: Сбор и сессии
        {
          id: 'n_start',
          lane: 'l_collect',
          col: 0,
          type: 'bpmn:StartEvent',
          eventDefinitionType: 'bpmn:TimerEventDefinition',
          name: 'Автоцикл /\n«Обновить»',
          labelOffset: { x: 0, y: 6 },
        },
        {
          id: 'n_sub_sync',
          lane: 'l_collect',
          col: 1,
          type: 'bpmn:SubProcess',
          name: '01. Сбор источников и\nматериалов к парам',
        },
        {
          id: 'n_keepalive',
          lane: 'l_collect',
          col: 2.3,
          type: 'bpmn:ServiceTask',
          name: 'Поддержание сессий\n(УрФУ / VK / eLearn)',
        },
        {
          id: 'n_ds_db',
          lane: 'l_collect',
          col: 3.7,
          type: 'bpmn:DataStoreReference',
          name: 'monitor.db +\nblobs/',
        },

        // Lane 1: Обработка и знания
        {
          id: 'n_sub_media',
          lane: 'l_process',
          col: 1,
          type: 'bpmn:SubProcess',
          name: '02. Материалы к парам,\nвидео CUDA и задачи',
        },
        {
          id: 'n_gw_split',
          lane: 'l_process',
          col: 2.2,
          type: 'bpmn:ParallelGateway',
          name: 'Параллельная\nпубликация',
          labelOffset: { x: 0, y: -76 },
        },
        {
          id: 'n_wiki',
          lane: 'l_process',
          col: 3.4,
          type: 'bpmn:ServiceTask',
          name: 'Wiki (agent digest) и\nвекторы bge-m3',
        },
        {
          id: 'n_ds_agent',
          lane: 'l_process',
          col: 4.6,
          type: 'bpmn:DataStoreReference',
          name: 'knowledge/ +\nembeddings.db',
        },

        // Lane 2: Сайт, группа и ИИ-агент
        {
          id: 'n_sub_group',
          lane: 'l_web',
          col: 2.2,
          type: 'bpmn:SubProcess',
          name: '03. Группа, староста\nи правки (VK ID)',
        },
        {
          id: 'n_sub_agent',
          lane: 'l_web',
          col: 3.4,
          type: 'bpmn:SubProcess',
          name: '04. ИИ-агент, RAG,\nнавыки и MCP',
        },
        {
          id: 'n_end',
          lane: 'l_web',
          col: 4.6,
          type: 'bpmn:EndEvent',
          name: 'Актуальная\nучебная база',
          labelOffset: { x: 0, y: 6 },
        },
      ],
      edges: [
        { from: 'n_start', to: 'n_sub_sync' },
        { from: 'n_sub_sync', to: 'n_keepalive', label: 'Сессии', labelOffset: { x: 0, y: -12 } },
        { from: 'n_sub_sync', to: 'n_ds_db', waypoints: (s, d, a) => {
          const p1 = a(s, 'top');
          const p2 = a(d, 'top');
          const yTop = p1.y - 28;
          return [p1, { x: p1.x, y: yTop }, { x: p2.x, y: yTop }, p2];
        }},
        { from: 'n_sub_sync', to: 'n_sub_media' },
        { from: 'n_sub_media', to: 'n_gw_split' },
        { from: 'n_gw_split', to: 'n_wiki' },
        { from: 'n_gw_split', to: 'n_sub_group' },
        { from: 'n_wiki', to: 'n_ds_agent' },
        { from: 'n_wiki', to: 'n_sub_agent' },
        { from: 'n_sub_group', to: 'n_sub_agent' },
        { from: 'n_sub_agent', to: 'n_end' },

        // Message Flows с верхним пулом (Пользователь / Староста)
        {
          from: 'p_user',
          to: 'n_keepalive',
          label: 'Вход SSO / VK',
          waypoints: (s, d, a) => {
            const dst = a(d, 'top');
            return [{ x: dst.x, y: Math.round(s.y + s.height) }, dst];
          },
          labelOffset: { x: 52, y: -10 },
        },
        {
          from: 'p_user',
          to: 'n_sub_group',
          label: 'Правки и задачи',
          waypoints: (s, d, a) => {
            const x = Math.round(d.x - 16);
            return [
              { x, y: Math.round(s.y + s.height) },
              { x, y: Math.round(d.y + d.height / 2) },
              a(d, 'left'),
            ];
          },
          labelOffset: { x: -56, y: -220 },
        },
        {
          from: 'n_sub_agent',
          to: 'p_user',
          label: 'Ответы, цитаты, Canvas',
          waypoints: (s, d, a) => {
            const x = Math.round(s.x + s.width + 26);
            return [
              a(s, 'right'),
              { x, y: Math.round(s.y + s.height / 2) },
              { x, y: Math.round(d.y + d.height) },
            ];
          },
          labelOffset: { x: 86, y: -232 },
        },

        // Message Flows с нижними внешними пулами
        {
          from: 'n_sub_sync',
          to: 'p_external',
          label: 'API / Playwright / HTTP',
          waypoints: (s, d, a) => {
            const x = Math.round(s.x - 32);
            return [
              a(s, 'left'),
              { x, y: Math.round(s.y + s.height / 2) },
              { x, y: Math.round(d.y) },
            ];
          },
          labelOffset: { x: -58, y: 120 },
        },
        {
          from: 'n_sub_media',
          to: 'p_compute',
          label: 'CUDA / NVENC / LLM',
          waypoints: (s, d, a) => {
            const src = a(s, 'bottom');
            const yMid = Math.round(d.y - 24);
            const xDst = Math.round(d.x + 80);
            return [src, { x: src.x, y: yMid }, { x: xDst, y: yMid }, { x: xDst, y: Math.round(d.y) }];
          },
          labelOffset: { x: 60, y: -12 },
        },
        {
          from: 'n_sub_agent',
          to: 'p_compute',
          label: 'bge-m3 / LM Studio / Ollama',
          waypoints: (s, d, a) => {
            const src = a(s, 'bottom');
            return [src, { x: src.x, y: Math.round(d.y) }];
          },
          labelOffset: { x: 96, y: 2 },
        },
      ],
    },

    // =========================================================================
    // 01. Сбор источников, поддержание сессий, раскрытие ссылок и очистка веба
    // =========================================================================
    {
      id: '01_sync_and_ingest',
      title: '01. Сбор источников, сессии и очистка веб-страниц',
      description:
        'Автообновление по таймеру APScheduler и вручную: тихое продление сессий (УрФУ / VK / eLearn), сбор постов и сроков, канонизация и классификация URL, веб-парсер с защитой от капч/WAF, экспорт Google Таблиц в XLSX, Reader Mode и дедупликация.',
      colStart: 220,
      colStep: 192,
      pools: [
        {
          id: 'p_sync',
          name: 'Сбор источников, сессии и очистка веб-страниц',
          x: 80,
          y: 40,
          width: 1960,
          height: 680,
          color: COLORS.mainPool,
          lanes: [
            { id: 'l_sched', name: 'Планировщик и сессии' },
            { id: 'l_conn', name: 'Коннекторы и URL' },
            { id: 'l_web', name: 'Веб-парсер (Reader Mode)' },
            { id: 'l_store', name: 'Файлы и хранилище' },
          ],
        },
      ],
      nodes: [
        // Lane 0: Планировщик и сессии
        {
          id: 's_start',
          lane: 'l_sched',
          col: 0,
          type: 'bpmn:StartEvent',
          eventDefinitionType: 'bpmn:TimerEventDefinition',
          name: 'Таймер / Кнопка\n«Обновить»',
          labelOffset: { x: 0, y: 6 },
        },
        {
          id: 's_keep',
          lane: 'l_sched',
          col: 1,
          type: 'bpmn:ServiceTask',
          name: 'Keepalive сессий\n(УрФУ 40 мин / VK)',
        },
        {
          id: 's_gw_auth',
          lane: 'l_sched',
          col: 2,
          type: 'bpmn:ExclusiveGateway',
          name: 'Доступ\nвалиден?',
          labelOffset: { x: 0, y: -74 },
        },
        {
          id: 's_login',
          lane: 'l_sched',
          col: 3,
          type: 'bpmn:UserTask',
          name: 'Вход в браузере\nи сохр. токена',
        },

        // Lane 1: Коннекторы и URL
        {
          id: 's_fetch',
          lane: 'l_conn',
          col: 3,
          type: 'bpmn:ServiceTask',
          name: 'Сбор постов и сроков\n(TG / VK / eLearn / ЛК)',
        },
        {
          id: 's_canon',
          lane: 'l_conn',
          col: 4,
          type: 'bpmn:ServiceTask',
          name: 'Канонизация URL и\nклассификация (6 типов)',
        },
        {
          id: 's_gw_kind',
          lane: 'l_conn',
          col: 5,
          type: 'bpmn:ExclusiveGateway',
          name: 'Тип ссылки?',
          labelOffset: { x: 0, y: -62 },
        },
        {
          id: 's_end_noacc',
          lane: 'l_conn',
          col: 7,
          type: 'bpmn:EndEvent',
          name: 'Помечено:\nno_access',
          labelOffset: { x: 0, y: -62 },
        },

        // Lane 2: Веб-парсер (Reader Mode)
        {
          id: 's_web_get',
          lane: 'l_web',
          col: 6,
          type: 'bpmn:ServiceTask',
          name: 'Веб / Playwright /\nXLSX / PDF до 100 МБ',
        },
        {
          id: 's_gw_cap',
          lane: 'l_web',
          col: 7,
          type: 'bpmn:ExclusiveGateway',
          name: 'Капча / WAF /\nЭкран входа?',
          labelOffset: { x: 0, y: 12 },
        },
        {
          id: 's_clean',
          lane: 'l_web',
          col: 8,
          type: 'bpmn:ServiceTask',
          name: 'Очистка Reader Mode,\nимена форм и дедуп',
        },
        {
          id: 's_ds_blobs',
          lane: 'l_web',
          col: 9,
          type: 'bpmn:DataStoreReference',
          name: 'monitor.db +\nblobs/',
        },

        // Lane 3: Файлы и хранилище
        {
          id: 's_res_files',
          lane: 'l_store',
          col: 6,
          type: 'bpmn:ServiceTask',
          name: 'Резолверы: Я.Диск,\neLearn, BBB, Толк, Видео',
        },
        {
          id: 's_save',
          lane: 'l_store',
          col: 8,
          type: 'bpmn:ServiceTask',
          name: 'Сохранить артефакты\nи привязки курсов',
        },
        {
          id: 's_end_ok',
          lane: 'l_store',
          col: 9,
          type: 'bpmn:EndEvent',
          name: 'Материалы\nсохранены',
          labelOffset: { x: 0, y: 6 },
        },
      ],
      edges: [
        { from: 's_start', to: 's_keep' },
        { from: 's_keep', to: 's_gw_auth' },
        { from: 's_gw_auth', to: 's_login', label: 'Истёк', labelOffset: { x: 0, y: -12 } },
        { from: 's_login', to: 's_fetch' },
        {
          from: 's_gw_auth',
          to: 's_fetch',
          label: 'Да',
          waypoints: (s, d, a) => {
            const p1 = a(s, 'bottom');
            const p2 = a(d, 'left');
            return [p1, { x: p1.x, y: p2.y }, p2];
          },
          labelOffset: { x: -24, y: -22 },
        },
        { from: 's_fetch', to: 's_canon' },
        { from: 's_canon', to: 's_gw_kind' },
        {
          from: 's_gw_kind',
          to: 's_web_get',
          label: 'Веб / Форма / PDF',
          waypoints: (s, d, a) => {
            const p1 = a(s, 'right');
            const p2 = a(d, 'top');
            return [p1, { x: p2.x, y: p1.y }, p2];
          },
          labelOffset: { x: 8, y: -16 },
        },
        {
          from: 's_gw_kind',
          to: 's_res_files',
          label: 'Я.Диск / Записи',
          waypoints: (s, d, a) => {
            const p1 = a(s, 'bottom');
            const p2 = a(d, 'left');
            return [p1, { x: p1.x, y: p2.y }, p2];
          },
          labelOffset: { x: -64, y: 20 },
        },
        { from: 's_web_get', to: 's_gw_cap' },
        { from: 's_gw_cap', to: 's_end_noacc', label: 'Да', labelOffset: { x: 18, y: 20 } },
        { from: 's_gw_cap', to: 's_clean', label: 'Нет', labelOffset: { x: 0, y: -12 } },
        { from: 's_clean', to: 's_save' },
        { from: 's_res_files', to: 's_save' },
        { from: 's_save', to: 's_end_ok' },
        {
          from: 's_save',
          to: 's_ds_blobs',
          waypoints: (s, d, a) => {
            const p1 = a(s, 'right');
            const p2 = a(d, 'bottom');
            return [{ x: p1.x, y: p1.y - 16 }, { x: p2.x, y: p1.y - 16 }, p2];
          },
        },
      ],
    },

    // =========================================================================
    // 02. Обработка документов, видео на CUDA и извлечение задач
    // =========================================================================
    {
      id: '02_media_and_tasks',
      title: '02. Обработка документов, видео на CUDA и извлечение задач',
      description:
        'Единый конвейер превращения сырых файлов и записей в индексируемые чанки, краткие конспекты и задачи: экстракторы документов + OCR Tesseract, сжатие видео 720p NVENC, расшифровка faster-whisper CUDA / whisper.cpp / Толк и LLM-разбор с защитой ручных правок.',
      colStart: 220,
      colStep: 196,
      pools: [
        {
          id: 'p_media',
          name: 'Обработка документов, видео на CUDA и извлечение задач',
          x: 80,
          y: 40,
          width: 1790,
          height: 680,
          color: COLORS.mainPool,
          lanes: [
            { id: 'm_docs', name: 'Документы и OCR' },
            { id: 'm_video', name: 'Видео и CUDA-речь' },
            { id: 'm_llm', name: 'Индекс и LLM-разбор' },
            { id: 'm_tasks', name: 'Задачи и защита правок' },
          ],
        },
      ],
      nodes: [
        // Lane 0: Документы и OCR
        {
          id: 'm_extract',
          lane: 'm_docs',
          col: 2,
          width: 158,
          height: 82,
          type: 'bpmn:ServiceTask',
          name: 'Экстракторы текста\n(PDF, DOCX, PPTX, XLSX)',
        },
        {
          id: 'm_gw_ocr',
          lane: 'm_docs',
          col: 3,
          type: 'bpmn:ExclusiveGateway',
          name: 'Скан или\nфото?',
          labelOffset: { x: 0, y: 12 },
        },
        {
          id: 'm_ocr',
          lane: 'm_docs',
          col: 4,
          type: 'bpmn:ServiceTask',
          name: 'Распознавание OCR\n(Tesseract rus+eng)',
        },
        {
          id: 'm_merge_doc',
          lane: 'm_docs',
          col: 5,
          type: 'bpmn:ExclusiveGateway',
        },

        // Lane 1: Видео и CUDA-речь
        {
          id: 'm_start',
          lane: 'm_video',
          col: 0,
          type: 'bpmn:StartEvent',
          name: 'Новый артефакт /\nЗагрузка видео',
          labelOffset: { x: 0, y: 6 },
        },
        {
          id: 'm_gw_type',
          lane: 'm_video',
          col: 1,
          type: 'bpmn:ExclusiveGateway',
          name: 'Тип\nматериала?',
          labelOffset: { x: -42, y: -74 },
        },
        {
          id: 'm_nvenc',
          lane: 'm_video',
          col: 2,
          type: 'bpmn:ServiceTask',
          name: 'Сжатие 720p на GPU\n(h264_nvenc) и очередь',
        },
        {
          id: 'm_whisper',
          lane: 'm_video',
          col: 3,
          type: 'bpmn:ServiceTask',
          name: 'Речь: faster-whisper CUDA\n/ whisper.cpp / Толк',
        },
        {
          id: 'm_slides',
          lane: 'm_video',
          col: 4,
          type: 'bpmn:ServiceTask',
          name: 'Привязка таймкодов\nк слайдам и экспорт',
        },
        {
          id: 'm_summary',
          lane: 'm_video',
          col: 5,
          type: 'bpmn:ServiceTask',
          name: 'Краткий конспект\n(обзор, главы, термины)',
        },

        // Lane 2: Индекс и LLM-разбор
        {
          id: 'm_posts',
          lane: 'm_llm',
          col: 2,
          type: 'bpmn:ServiceTask',
          name: 'Индексация текстов\nпостов чатов и eLearn',
        },
        {
          id: 'm_chunks',
          lane: 'm_llm',
          col: 5,
          type: 'bpmn:ServiceTask',
          name: 'Запись в chunks и\nполнотекст FTS5',
        },
        {
          id: 'm_analyze',
          lane: 'm_llm',
          col: 6,
          type: 'bpmn:ServiceTask',
          name: 'LLM-анализ: курс,\nзадачи, сроки, шаги',
        },
        {
          id: 'm_keep_edit',
          lane: 'm_llm',
          col: 7,
          type: 'bpmn:ServiceTask',
          name: 'Сохранить ручные\nправки (meta.edited)',
        },
        {
          id: 'm_ds_chunks',
          lane: 'm_llm',
          col: 8,
          type: 'bpmn:DataStoreReference',
          name: 'chunks + FTS5\n+ tasks',
        },

        // Lane 3: Задачи и защита правок
        {
          id: 'm_gw_edited',
          lane: 'm_tasks',
          col: 6,
          type: 'bpmn:ExclusiveGateway',
          name: 'Правлено\nвручную?',
          labelOffset: { x: -48, y: 8 },
        },
        {
          id: 'm_upsert_task',
          lane: 'm_tasks',
          col: 7,
          type: 'bpmn:ServiceTask',
          name: 'Создать / обновить\nзадачи и дедлайны',
        },
        {
          id: 'm_end',
          lane: 'm_tasks',
          col: 8,
          type: 'bpmn:EndEvent',
          name: 'Готово на сайте\nи в поиске',
          labelOffset: { x: 0, y: 6 },
        },
      ],
      edges: [
        { from: 'm_start', to: 'm_gw_type' },
        {
          from: 'm_gw_type',
          to: 'm_extract',
          label: 'Документ / Веб',
          waypoints: (s, d, a) => {
            const p1 = a(s, 'top');
            const p2 = a(d, 'left');
            return [p1, { x: p1.x, y: p2.y }, p2];
          },
          labelOffset: { x: 46, y: -24 },
        },
        { from: 'm_gw_type', to: 'm_nvenc', label: 'Видео', labelOffset: { x: 0, y: -12 } },
        {
          from: 'm_gw_type',
          to: 'm_posts',
          label: 'Пост',
          waypoints: (s, d, a) => {
            const p1 = a(s, 'bottom');
            const p2 = a(d, 'left');
            return [p1, { x: p1.x, y: p2.y }, p2];
          },
          labelOffset: { x: -24, y: 12 },
        },

        // Ветка документов
        { from: 'm_extract', to: 'm_gw_ocr' },
        { from: 'm_gw_ocr', to: 'm_ocr', label: 'Да', labelOffset: { x: 0, y: -12 } },
        { from: 'm_ocr', to: 'm_merge_doc' },
        {
          from: 'm_gw_ocr',
          to: 'm_merge_doc',
          label: 'Нет',
          waypoints: (s, d, a) => {
            const p1 = a(s, 'top');
            const p2 = a(d, 'top');
            const yTop = p1.y - 24;
            return [p1, { x: p1.x, y: yTop }, { x: p2.x, y: yTop }, p2];
          },
          labelOffset: { x: 0, y: -12 },
        },
        {
          from: 'm_merge_doc',
          to: 'm_chunks',
          waypoints: (s, d, a) => {
            const p1 = a(s, 'right');
            const p2 = a(d, 'top');
            const xRight = p1.x + 76;
            return [p1, { x: xRight, y: p1.y }, { x: xRight, y: p2.y - 26 }, { x: p2.x + 28, y: p2.y - 26 }, { x: p2.x + 28, y: p2.y }];
          },
        },

        // Ветка видео
        { from: 'm_nvenc', to: 'm_whisper' },
        { from: 'm_whisper', to: 'm_slides' },
        { from: 'm_slides', to: 'm_summary' },
        { from: 'm_summary', to: 'm_chunks' },

        // Ветка постов -> общий индекс и LLM
        { from: 'm_posts', to: 'm_chunks' },
        { from: 'm_chunks', to: 'm_analyze' },
        { from: 'm_analyze', to: 'm_gw_edited' },
        { from: 'm_gw_edited', to: 'm_upsert_task', label: 'Нет', labelOffset: { x: 0, y: 16 } },
        {
          from: 'm_gw_edited',
          to: 'm_keep_edit',
          label: 'Да',
          waypoints: (s, d, a) => {
            const p1 = a(s, 'right');
            const p2 = a(d, 'left');
            const xMid = Math.round((p1.x + p2.x) / 2);
            return [p1, { x: xMid, y: p1.y }, { x: xMid, y: p2.y }, p2];
          },
          labelOffset: { x: -24, y: -24 },
        },
        { from: 'm_upsert_task', to: 'm_end' },
        {
          from: 'm_keep_edit',
          to: 'm_end',
          waypoints: (s, d, a) => {
            const p1 = a(s, 'right');
            const p2 = a(d, 'top');
            const xMid = p1.x + 26;
            return [p1, { x: xMid, y: p1.y }, { x: xMid, y: p2.y - 24 }, { x: p2.x, y: p2.y - 24 }, p2];
          },
        },
        { from: 'm_keep_edit', to: 'm_ds_chunks' },
      ],
    },

    // =========================================================================
    // 03. Совместная работа группы и старосты (VK ID и предложения правок)
    // =========================================================================
    {
      id: '03_group_collaboration',
      title: '03. Совместная работа группы и старосты (VK ID и правки)',
      description:
        'Collaboration-схема работы группы через PUBLIC_URL и Tailscale Funnel: вступление по ссылке-приглашению с авторизацией VK ID, личные правки задач и расписания, механизм «Предложить группе» и модерация старостой (ответственным).',
      colStart: 215,
      colStep: 190,
      pools: [
        {
          id: 'g_member',
          name: 'Участник группы (Студент)',
          x: 80,
          y: 40,
          width: 1740,
          height: 185,
          color: COLORS.userPool,
        },
        {
          id: 'g_sys',
          name: 'Система «Монитор» (PUBLIC_URL / Tailscale Funnel)',
          x: 80,
          y: 265,
          width: 1740,
          height: 200,
          color: COLORS.mainPool,
        },
        {
          id: 'g_steward',
          name: 'Староста (Ответственный)',
          x: 80,
          y: 505,
          width: 1740,
          height: 245,
          color: COLORS.stewardPool,
        },
      ],
      nodes: [
        // Pool 1: Участник группы
        {
          id: 'g_start',
          pool: 'g_member',
          col: 0,
          type: 'bpmn:StartEvent',
          name: 'Переход по\nприглашению',
          labelOffset: { x: 0, y: 6 },
        },
        {
          id: 'g_vk_btn',
          pool: 'g_member',
          col: 1,
          type: 'bpmn:UserTask',
          name: 'Вход через\nVK ID',
        },
        {
          id: 'g_edit_local',
          pool: 'g_member',
          col: 3.1,
          type: 'bpmn:UserTask',
          name: 'Личная правка\nзадачи или пары',
        },
        {
          id: 'g_gw_prop',
          pool: 'g_member',
          col: 4.3,
          type: 'bpmn:ExclusiveGateway',
          name: 'Предложить\nгруппе?',
          labelOffset: { x: 0, y: -74 },
        },
        {
          id: 'g_send_prop',
          pool: 'g_member',
          col: 5.4,
          type: 'bpmn:UserTask',
          name: '«Предложить группе»\nс комментарием',
        },
        {
          id: 'g_end_local',
          pool: 'g_member',
          col: 7.5,
          type: 'bpmn:EndEvent',
          name: 'Видно только\nу автора',
          labelOffset: { x: 0, y: 6 },
        },

        // Pool 2: Система «Монитор»
        {
          id: 'g_oauth',
          pool: 'g_sys',
          col: 1,
          type: 'bpmn:ServiceTask',
          name: 'Rate limit (20/10м)\nи проверка VK OAuth',
        },
        {
          id: 'g_member_add',
          pool: 'g_sys',
          col: 2.05,
          type: 'bpmn:ServiceTask',
          name: 'Создать Membership\nи профиль из ВК',
        },
        {
          id: 'g_save_overlay',
          pool: 'g_sys',
          col: 3.1,
          type: 'bpmn:ServiceTask',
          name: 'Сохранить оверлей\n(TaskState / Override)',
        },
        {
          id: 'g_save_cr',
          pool: 'g_sys',
          col: 5.4,
          type: 'bpmn:ServiceTask',
          name: 'Создать заявку\nChangeRequest',
        },
        {
          id: 'g_apply_all',
          pool: 'g_sys',
          col: 6.9,
          type: 'bpmn:ServiceTask',
          name: 'Обновить для всех и\nсбросить оверлей',
        },
        {
          id: 'g_end_sys',
          pool: 'g_sys',
          col: 7.9,
          type: 'bpmn:EndEvent',
          name: 'Правка стала\nобщей',
          labelOffset: { x: 0, y: 6 },
        },

        // Pool 3: Староста
        {
          id: 'g_st_start',
          pool: 'g_steward',
          col: 4.1,
          type: 'bpmn:StartEvent',
          eventDefinitionType: 'bpmn:MessageEventDefinition',
          name: 'Заявка в очереди\nгруппы',
          labelOffset: { x: 0, y: 6 },
        },
        {
          id: 'g_st_review',
          pool: 'g_steward',
          col: 5.0,
          type: 'bpmn:UserTask',
          name: 'Проверить diff\n«было / стало»',
        },
        {
          id: 'g_gw_dec',
          pool: 'g_steward',
          col: 5.9,
          type: 'bpmn:ExclusiveGateway',
          name: 'Решение\nстаросты?',
          labelOffset: { x: 0, y: -74 },
        },
        {
          id: 'g_st_accept',
          pool: 'g_steward',
          col: 6.9,
          dy: -40,
          width: 140,
          height: 66,
          type: 'bpmn:UserTask',
          name: 'Нажать «Принять»',
        },
        {
          id: 'g_end_acc',
          pool: 'g_steward',
          col: 7.9,
          dy: -40,
          type: 'bpmn:EndEvent',
          name: 'Принято',
          labelOffset: { x: 0, y: 6 },
        },
        {
          id: 'g_end_rej',
          pool: 'g_steward',
          col: 6.9,
          dy: 46,
          type: 'bpmn:EndEvent',
          name: 'Отклонено (остаётся\nличной у автора)',
          labelOffset: { x: 0, y: 6 },
        },
      ],
      edges: [
        // Потоки внутри пула Участника
        { from: 'g_start', to: 'g_vk_btn' },
        { from: 'g_vk_btn', to: 'g_edit_local' },
        { from: 'g_edit_local', to: 'g_gw_prop' },
        { from: 'g_gw_prop', to: 'g_send_prop', label: 'Да', labelOffset: { x: 0, y: -12 } },
        {
          from: 'g_gw_prop',
          to: 'g_end_local',
          label: 'Нет',
          waypoints: (s, d, a) => {
            const p1 = a(s, 'top');
            const p2 = a(d, 'top');
            const yTop = p1.y - 24;
            return [p1, { x: p1.x, y: yTop }, { x: p2.x, y: yTop }, p2];
          },
          labelOffset: { x: 40, y: -12 },
        },

        // Потоки внутри пула Системы
        { from: 'g_oauth', to: 'g_member_add' },
        { from: 'g_save_overlay', to: 'g_save_cr' },
        { from: 'g_apply_all', to: 'g_end_sys' },

        // Потоки внутри пула Старосты
        { from: 'g_st_start', to: 'g_st_review' },
        { from: 'g_st_review', to: 'g_gw_dec' },
        {
          from: 'g_gw_dec',
          to: 'g_st_accept',
          label: 'Принять',
          waypoints: (s, d, a) => {
            const p1 = a(s, 'right');
            const p2 = a(d, 'left');
            return [p1, { x: p1.x + 28, y: p1.y }, { x: p1.x + 28, y: p2.y }, p2];
          },
          labelOffset: { x: 24, y: -34 },
        },
        { from: 'g_st_accept', to: 'g_end_acc' },
        {
          from: 'g_gw_dec',
          to: 'g_end_rej',
          label: 'Отклонить',
          waypoints: (s, d, a) => {
            const p1 = a(s, 'bottom');
            const p2 = a(d, 'left');
            return [p1, { x: p1.x, y: p2.y }, p2];
          },
          labelOffset: { x: 30, y: -12 },
        },

        // Message Flows между пулами (строго валидные по BPMN 2.0!)
        { from: 'g_vk_btn', to: 'g_oauth', label: 'HTTPS / OAuth', labelOffset: { x: 52, y: -6 } },
        {
          from: 'g_member_add',
          to: 'g_edit_local',
          label: 'Сессия',
          waypoints: (s, d, a) => {
            const p1 = a(s, 'top');
            const p2 = a(d, 'left');
            return [p1, { x: p1.x, y: p2.y }, p2];
          },
          labelOffset: { x: -24, y: 12 },
        },
        { from: 'g_edit_local', to: 'g_save_overlay', label: 'PATCH', labelOffset: { x: 26, y: -6 } },
        { from: 'g_send_prop', to: 'g_save_cr', label: 'POST /api/changes', labelOffset: { x: 64, y: -18 } },
        {
          from: 'g_save_cr',
          to: 'g_st_start',
          label: 'Очередь правок',
          waypoints: (s, d, a) => {
            const p1 = a(s, 'bottom');
            const p2 = a(d, 'top');
            const yMid = Math.round((p1.y + p2.y) / 2);
            return [p1, { x: p1.x, y: yMid }, { x: p2.x, y: yMid }, p2];
          },
          labelOffset: { x: -72, y: -12 },
        },
        { from: 'g_st_accept', to: 'g_apply_all', label: 'POST /accept', labelOffset: { x: 46, y: 0 } },
      ],
    },

    // =========================================================================
    // 04. ИИ-агент, Knowledge Wiki, локальный RAG (bge-m3), навыки и MCP
    // =========================================================================
    {
      id: '04_ai_agent_and_rag',
      title: '04. ИИ-агент, Knowledge Wiki, локальный RAG и MCP',
      description:
        'Два контура интеллектуальной системы: подготовка базы знаний (переваривание Wiki + локальная векторизация text-embedding-bge-m3) и живой потоковый диалог /chat (автодетект tools vs авто-RAG, гибридный поиск FTS5+RRF, песочница, навыки SKILL.md, MCP, парсер <think>, цитаты [S1..Sn] и Canvas).',
      colStart: 220,
      colStep: 194,
      pools: [
        {
          id: 'p_agent',
          name: 'ИИ-агент, Knowledge Wiki, локальный RAG (bge-m3), навыки и MCP',
          x: 80,
          y: 40,
          width: 1780,
          height: 680,
          color: COLORS.mainPool,
          lanes: [
            { id: 'a_ui', name: 'Пользователь (/chat и CLI)' },
            { id: 'a_run', name: 'Оркестратор агента (SSE)' },
            { id: 'a_tools', name: 'Wiki, RAG, Песочница, MCP' },
            { id: 'a_llm', name: 'LLM и Эмбеддинги' },
          ],
        },
      ],
      nodes: [
        // Lane 0: Пользователь (/chat и CLI)
        {
          id: 'a_start_idx',
          lane: 'a_ui',
          col: 0,
          type: 'bpmn:StartEvent',
          name: 'CLI / Кнопка\n«Переварить»',
          labelOffset: { x: 0, y: 6 },
        },
        {
          id: 'a_start_chat',
          lane: 'a_ui',
          col: 3.2,
          type: 'bpmn:StartEvent',
          name: 'Запрос в /chat\n(+ черновики)',
          labelOffset: { x: 0, y: 6 },
        },
        {
          id: 'a_view',
          lane: 'a_ui',
          col: 6.5,
          type: 'bpmn:UserTask',
          name: 'Ответ, цитаты [S1..Sn],\nMermaid / Chart / Canvas',
        },
        {
          id: 'a_end_chat',
          lane: 'a_ui',
          col: 7.8,
          type: 'bpmn:EndEvent',
          name: 'Сохранено в\nchat_messages',
          labelOffset: { x: 0, y: 6 },
        },

        // Lane 1: Оркестратор агента (SSE)
        {
          id: 'a_end_idx',
          lane: 'a_run',
          col: 2.0,
          type: 'bpmn:EndEvent',
          name: 'База знаний\nобновлена',
          labelOffset: { x: 0, y: -62 },
        },
        {
          id: 'a_prep',
          lane: 'a_run',
          col: 3.2,
          type: 'bpmn:ServiceTask',
          name: 'Сборка истории, курса\nи навыков SKILL.md',
        },
        {
          id: 'a_gw_tools',
          lane: 'a_run',
          col: 4.2,
          type: 'bpmn:ExclusiveGateway',
          name: 'Поддержка\ntools?',
          labelOffset: { x: 0, y: -74 },
        },
        {
          id: 'a_loop',
          lane: 'a_run',
          col: 5.3,
          type: 'bpmn:ServiceTask',
          name: 'Цикл tool-calling\n(до 8 шагов)',
        },
        {
          id: 'a_stream',
          lane: 'a_run',
          col: 6.5,
          type: 'bpmn:ServiceTask',
          name: 'Парсер <think>, книга\nцитат и поток SSE',
        },

        // Lane 2: Wiki, RAG, Песочница, MCP
        {
          id: 'a_digest',
          lane: 'a_tools',
          col: 0.9,
          type: 'bpmn:ServiceTask',
          name: 'agent digest: Wiki\nи конфликты терминов',
        },
        {
          id: 'a_embed',
          lane: 'a_tools',
          col: 2.0,
          type: 'bpmn:ServiceTask',
          name: 'agent embed: индекс\nчанков (float16)',
        },
        {
          id: 'a_autorag',
          lane: 'a_tools',
          col: 4.2,
          type: 'bpmn:ServiceTask',
          name: 'Авто-RAG: Wiki + RRF-\nпоиск + задачи и файлы',
        },
        {
          id: 'a_tool_exec',
          lane: 'a_tools',
          col: 5.3,
          type: 'bpmn:ServiceTask',
          name: 'Инструменты: FTS5+RRF,\nПесочница, SKILL.md, MCP',
        },
        {
          id: 'a_ds_agent',
          lane: 'a_tools',
          col: 7.8,
          dy: -16,
          type: 'bpmn:DataStoreReference',
          name: 'data/agent/\n(Wiki, RRF, workspace)',
        },

        // Lane 3: Локальная LLM и Эмбеддинги
        {
          id: 'a_llm_digest',
          lane: 'a_llm',
          col: 0.9,
          type: 'bpmn:ServiceTask',
          name: 'Локальная LLM:\nпереваривание лекций',
        },
        {
          id: 'a_bge',
          lane: 'a_llm',
          col: 2.0,
          type: 'bpmn:ServiceTask',
          name: 'LM Studio (GPU):\ntext-embedding-bge-m3',
        },
        {
          id: 'a_llm_call',
          lane: 'a_llm',
          col: 5.3,
          type: 'bpmn:ServiceTask',
          name: 'Локальная LLM\n(LM Studio / Ollama)',
        },
        {
          id: 'a_llm_gen',
          lane: 'a_llm',
          col: 6.5,
          type: 'bpmn:ServiceTask',
          name: 'Стриминг токенов и\nвиджетов (Mermaid/Chart)',
        },
      ],
      edges: [
        // Контур 1: Подготовка Wiki + локальные эмбеддинги
        {
          from: 'a_start_idx',
          to: 'a_digest',
          waypoints: (s, d, a) => {
            const p1 = a(s, 'bottom');
            const p2 = a(d, 'left');
            return [p1, { x: p1.x, y: p2.y }, p2];
          },
        },
        { from: 'a_digest', to: 'a_llm_digest' },
        {
          from: 'a_llm_digest',
          to: 'a_embed',
          waypoints: (s, d, a) => {
            const p1 = a(s, 'right');
            const p2 = a(d, 'left');
            const xMid = Math.round((p1.x + p2.x) / 2);
            return [p1, { x: xMid, y: p1.y }, { x: xMid, y: p2.y }, p2];
          },
        },
        { from: 'a_embed', to: 'a_bge' },
        {
          from: 'a_bge',
          to: 'a_end_idx',
          waypoints: (s, d, a) => {
            const p1 = a(s, 'right');
            const p2 = a(d, 'right');
            const xRight = p1.x + 22;
            return [p1, { x: xRight, y: p1.y }, { x: xRight, y: p2.y }, p2];
          },
        },

        // Контур 2: Живой диалог /chat
        { from: 'a_start_chat', to: 'a_prep' },
        { from: 'a_prep', to: 'a_gw_tools' },
        { from: 'a_gw_tools', to: 'a_loop', label: 'Да', labelOffset: { x: 0, y: -12 } },
        { from: 'a_gw_tools', to: 'a_autorag', label: 'Нет (авто-RAG)', labelOffset: { x: 56, y: 18 } },
        { from: 'a_loop', to: 'a_tool_exec' },
        { from: 'a_tool_exec', to: 'a_llm_call' },
        {
          from: 'a_autorag',
          to: 'a_llm_call',
          waypoints: (s, d, a) => {
            const p1 = a(s, 'bottom');
            const p2 = a(d, 'left');
            return [p1, { x: p1.x, y: p2.y }, p2];
          },
        },
        { from: 'a_llm_call', to: 'a_llm_gen' },
        { from: 'a_llm_gen', to: 'a_stream' },
        { from: 'a_stream', to: 'a_view' },
        { from: 'a_view', to: 'a_end_chat' },
        {
          from: 'a_tool_exec',
          to: 'a_ds_agent',
          waypoints: (s, d, a) => {
            const p1 = a(s, 'right');
            const p2 = a(d, 'left');
            return [p1, p2];
          },
        },
      ],
    },
    // =========================================================================
    // 05. Чёрный и белый ящик личного ИИ-агента «Монитор» (BPMN 2.0)
    // =========================================================================
    {
      id: '05_black_white_box',
      title: '05. Чёрный и белый ящик личного ИИ-агента «Монитор»',
      description:
        'Представление системы в нотации BPMN 2.0: внешние входы и выходы (Чёрный ящик) и 5 внутренних модулей (Белый ящик) на локальном стеке.',
      colStart: 255,
      colStep: 235,
      pools: [
        {
          id: 'bw_student',
          name: 'Студент (Веб-интерфейс и личный чат /chat)',
          x: 100,
          y: 36,
          width: 1220,
          height: 66,
          collapsed: true,
          color: COLORS.userPool,
        },
        {
          id: 'bw_agent',
          name: 'Личный ИИ-агент «Монитор» (Чёрный ящик → Белый ящик)',
          x: 100,
          y: 152,
          width: 1220,
          height: 390,
          color: COLORS.mainPool,
          lanes: [
            { id: 'bw_l_ui', name: 'Наставник и интерфейс' },
            { id: 'bw_l_mem', name: 'Сбор и память агента' },
          ],
        },
        {
          id: 'bw_channels',
          name: 'Учебные каналы и материалы к парам (eLearn, ЛК, Telegram, VK, Я.Диск)',
          x: 100,
          y: 594,
          width: 600,
          height: 66,
          collapsed: true,
          color: COLORS.externalPool,
        },
        {
          id: 'bw_gpu',
          name: 'Локальный GPU-контур (LM Studio / Ollama, bge-m3, CUDA Whisper)',
          x: 720,
          y: 594,
          width: 600,
          height: 66,
          collapsed: true,
          color: COLORS.externalPool,
        },
      ],
      nodes: [
        {
          id: 'bw_start',
          lane: 'bw_l_mem',
          col: 0,
          type: 'bpmn:StartEvent',
          name: 'Новые данные',
          labelOffset: { x: 0, y: 6 },
        },
        {
          id: 'bw_s1',
          lane: 'bw_l_mem',
          col: 1,
          type: 'bpmn:SubProcess',
          name: '1. Источники и\nматериалы к парам',
        },
        {
          id: 'bw_s2',
          lane: 'bw_l_mem',
          col: 2.25,
          type: 'bpmn:SubProcess',
          name: '2. GPU-обработка\n(NVENC + Whisper)',
        },
        {
          id: 'bw_s3',
          lane: 'bw_l_mem',
          col: 3.45,
          type: 'bpmn:ServiceTask',
          name: '3. Память агента:\nFTS5 + bge-m3 + Wiki',
        },
        {
          id: 'bw_ds',
          lane: 'bw_l_mem',
          col: 4.35,
          type: 'bpmn:DataStoreReference',
          name: 'SQLite +\nWiki + bge-m3',
        },
        {
          id: 'bw_s4',
          lane: 'bw_l_ui',
          col: 1.8,
          type: 'bpmn:ServiceTask',
          name: '4. Локальный ИИ-наставник\n(Режим наставника, В&В)',
          color: COLORS.gateway,
        },
        {
          id: 'bw_s5',
          lane: 'bw_l_ui',
          col: 3.45,
          type: 'bpmn:UserTask',
          name: '5. Веб-интерфейс:\nСегодня, Граф, Экзамен, Чат',
        },
        {
          id: 'bw_end',
          lane: 'bw_l_ui',
          col: 4.35,
          type: 'bpmn:EndEvent',
          name: 'Ответ с [S1..Sn]',
          labelOffset: { x: 0, y: 6 },
        },
      ],
      edges: [
        { from: 'bw_start', to: 'bw_s1' },
        { from: 'bw_s1', to: 'bw_s2' },
        { from: 'bw_s2', to: 'bw_s3' },
        { from: 'bw_s3', to: 'bw_ds' },
        {
          from: 'bw_s3',
          to: 'bw_s4',
          waypoints: (s, d, a) => {
            const p1 = a(s, 'top');
            const p2 = a(d, 'bottom');
            const yMid = Math.round((p1.y + p2.y) / 2);
            return [p1, { x: p1.x, y: yMid }, { x: p2.x, y: yMid }, p2];
          },
        },
        { from: 'bw_s4', to: 'bw_s5' },
        { from: 'bw_s5', to: 'bw_end' },
        {
          from: 'bw_channels',
          to: 'bw_s1',
          label: 'Посты, файлы, записи',
          labelOffset: { x: 64, y: 0 },
          waypoints: (s, d, a) => {
            const p2 = a(d, 'bottom');
            return [{ x: p2.x, y: s.y }, p2];
          },
        },
        {
          from: 'bw_s2',
          to: 'bw_gpu',
          label: 'CUDA Whisper',
          labelOffset: { x: 48, y: 0 },
          waypoints: (s, d, a) => {
            const p1 = a(s, 'bottom');
            return [p1, { x: p1.x, y: d.y }];
          },
        },
        {
          from: 'bw_s3',
          to: 'bw_gpu',
          label: 'bge-m3 / LLM',
          labelOffset: { x: 48, y: 0 },
          waypoints: (s, d, a) => {
            const p1 = a(s, 'bottom');
            return [p1, { x: p1.x, y: d.y }];
          },
        },
        {
          from: 'bw_student',
          to: 'bw_s4',
          label: 'Запрос / черновик',
          labelOffset: { x: 58, y: 0 },
          waypoints: (s, d, a) => {
            const p2 = a(d, 'top');
            return [{ x: p2.x, y: s.y + s.height }, p2];
          },
        },
        {
          from: 'bw_s5',
          to: 'bw_student',
          label: 'Дедлайны, граф, цитаты',
          labelOffset: { x: 74, y: 0 },
          waypoints: (s, d, a) => {
            const p1 = a(s, 'top');
            return [p1, { x: p1.x, y: d.y + d.height }];
          },
        },
      ],
    },
  ];

  global.MONITOR_BPMN = { DIAGRAMS, buildDiagram };
})(window);
