// Cultivation goals: searchable operator picker, phase-aware auto-elite readiness,
// red-ticket catalyst conversion, material gap estimate, and OperProgress mastery.

var CULTIVATION_DEFAULT_MAX_LEVELS = {
  6: [50, 80, 90],
  5: [50, 70, 80],
  4: [45, 60, 70],
  3: [40, 55],
  2: [30],
  1: [30],
};

var CULTIVATION_RUNTIME_LABELS = {
  idle: '空闲',
  scanning: '库存识别中',
  running: '培养刷取中',
  done: '已完成',
  error: '异常',
};

// Virtual plan keys and fallback display names so raw item ids never leak.
var CULTIVATION_VIRTUAL_ITEM_NAMES = {
  EXP: '经验值',
  '4006': '采购凭证',
  '32001': '芯片助剂',
};

function cultivationState() {
  if (!S.cultivation) S.cultivation = {};
  var state = S.cultivation;
  if (state.goalBusyId === undefined) state.goalBusyId = '';
  if (state.fetchSeq === undefined) state.fetchSeq = 0;
  if (state.catalog === undefined) state.catalog = null;
  if (state.catalogVersion === undefined) state.catalogVersion = '';
  if (state.pollFingerprint === undefined) state.pollFingerprint = '';
  if (state.balanceDirty === undefined) state.balanceDirty = false;
  if (state.balanceSaving === undefined) state.balanceSaving = false;
  if (state.masteryDraft === undefined) state.masteryDraft = null;
  if (state.masteryQuery === undefined) state.masteryQuery = '';
  if (state.masterySaving === undefined) state.masterySaving = false;
  if (state.masteryBusyId === undefined) state.masteryBusyId = '';
  if (state.masteryError === undefined) state.masteryError = '';
  if (state.masteryNotice === undefined) state.masteryNotice = '';
  if (state.activeSearchId === undefined) state.activeSearchId = '';
  if (state.actAgentDraft === undefined) state.actAgentDraft = null;
  if (state.actAgentDirty === undefined) state.actAgentDirty = false;
  if (state.actAgentSaving === undefined) state.actAgentSaving = false;
  if (state.actAgentError === undefined) state.actAgentError = '';
  if (state.actAgentNotice === undefined) state.actAgentNotice = '';
  if (state.activeTab === undefined) state.activeTab = 'goals';
  return state;
}

function cultivationSetTab(tab) {
  var state = cultivationState();
  var next = (tab === 'activity' || tab === 'mastery') ? tab : 'goals';
  state.activeTab = next;
  if (typeof document !== 'undefined' && typeof document.getElementById === 'function') {
    var tabs = ['goals', 'activity', 'mastery'];
    var mounted = false;
    tabs.forEach(function(key) {
      var btn = document.getElementById('cultTabBtn_' + key);
      var panel = document.getElementById('cultTabPanel_' + key);
      if (btn && btn.classList) {
        btn.classList.toggle('is-active', key === next);
        btn.setAttribute('aria-selected', key === next ? 'true' : 'false');
        mounted = true;
      }
      if (panel && panel.classList) {
        var wasActive = panel.classList.contains('is-active');
        panel.classList.toggle('is-active', key === next);
        panel.classList.toggle('is-switching', key === next && !wasActive);
        mounted = true;
      }
    });
    if (mounted) return;
  }
  if (typeof render === 'function' && S.page === 'cultivation') render();
}

function cultivationData() {
  return cultivationState().data || {};
}

function cultivationMastery() {
  var mastery = cultivationData().mastery || {};
  return {
    enabled: !!mastery.enabled,
    plans: Array.isArray(mastery.plans) ? mastery.plans : [],
    runtime: mastery.runtime || {status: 'idle', message: '', updated_at: ''},
    fast_schedule: (mastery.fast_schedule && typeof mastery.fast_schedule === 'object')
      ? mastery.fast_schedule
      : null,
  };
}

function cultivationMasteryFastSchedule() {
  var mastery = cultivationMastery();
  var raw = mastery.fast_schedule || {};
  var enabled = !!raw.enabled;
  var defaultStatus = enabled ? (mastery.enabled ? 'idle' : 'disabled') : 'disabled';
  return {
    enabled: enabled,
    coalesce_minutes: Number(raw.coalesce_minutes) > 0 ? Number(raw.coalesce_minutes) : 30,
    buffer_minutes: (raw.buffer_minutes !== undefined && raw.buffer_minutes !== null && raw.buffer_minutes !== '' && Number(raw.buffer_minutes) >= 0)
      ? Number(raw.buffer_minutes)
      : 4,
    max_wakes_24h: Number(raw.max_wakes_24h) > 0 ? Number(raw.max_wakes_24h) : 4,
    max_retries: Number(raw.max_retries) > 0 ? Number(raw.max_retries) : 3,
    max_busy_reschedules: Number(raw.max_busy_reschedules) > 0 ? Number(raw.max_busy_reschedules) : 2,
    status: String(raw.status || defaultStatus),
    status_label: String(raw.status_label || ''),
    reason: String(raw.reason || ''),
    circuit_reason: String(raw.circuit_reason || ''),
    circuit_open_until: String(raw.circuit_open_until || ''),
    operator_id: String(raw.operator_id || ''),
    operator_name: String(raw.operator_name || ''),
    skill_index: Number(raw.skill_index) || 0,
    target_level: Number(raw.target_level) || 0,
    step_key: String(raw.step_key || ''),
    trainer_name: String(raw.trainer_name || ''),
    trainer_bonus_pct: (raw.trainer_bonus_pct !== null && raw.trainer_bonus_pct !== undefined && raw.trainer_bonus_pct !== '')
      ? Number(raw.trainer_bonus_pct)
      : null,
    time_source: String(raw.time_source || 'none'),
    time_source_detail: String(raw.time_source_detail || ''),
    estimated_finish_at: String(raw.estimated_finish_at || ''),
    next_wake_at: String(raw.next_wake_at || ''),
    coalesced_into_at: String(raw.coalesced_into_at || ''),
    coalesced_into_label: String(raw.coalesced_into_label || ''),
    deferred_until: String(raw.deferred_until || ''),
    last_probe_at: String(raw.last_probe_at || ''),
    last_wake_at: String(raw.last_wake_at || ''),
    last_wake_result: String(raw.last_wake_result || ''),
    last_wake_error: String(raw.last_wake_error || ''),
    updated_at: String(raw.updated_at || ''),
    wakes_24h: Math.max(0, Number(raw.wakes_24h) || 0),
    retry_count: Math.max(0, Number(raw.retry_count) || 0),
    busy_reschedules: Math.max(0, Number(raw.busy_reschedules) || 0),
    skipped_step_key: String(raw.skipped_step_key || ''),
    next_step_material_state: String(raw.next_step_material_state || 'none'),
    next_step_label: String(raw.next_step_label || ''),
    tracked_step_key: String(raw.tracked_step_key || ''),
    tracked_operator_id: String(raw.tracked_operator_id || ''),
    tracked_started_at: String(raw.tracked_started_at || ''),
    tracked_level: Number(raw.tracked_level) || 0,
    tracked_used_reducetime: !!raw.tracked_used_reducetime,
    reducetime_chain_active: !!raw.reducetime_chain_active,
  };
}

var CULTIVATION_PRIORITY_MODES = ['cultivation_first', 'activity_first'];
var CULTIVATION_MEDICINE_MODES = ['expire_only', 'cultivation_all', 'strict_none'];
var CULTIVATION_FALLBACK_MODES = ['weekly', 'stage'];

function cultivationWeeklyContext() {
  var ctx = cultivationData().weekly_context;
  return (ctx && typeof ctx === 'object') ? ctx : {};
}

function cultivationNormalizeSettingsDraft(raw, patch) {
  var base = (raw && typeof raw === 'object') ? raw : {};
  var merged = Object.assign({}, base, patch || {});
  var wctx = cultivationWeeklyContext();
  var defaultThreshold = Number.isInteger(wctx.activity_threshold) ? wctx.activity_threshold : 80;
  var priorityMode = String(merged.priority_mode || 'cultivation_first');
  if (CULTIVATION_PRIORITY_MODES.indexOf(priorityMode) < 0) priorityMode = 'cultivation_first';
  var medicineMode = String(merged.medicine_mode || 'expire_only');
  if (CULTIVATION_MEDICINE_MODES.indexOf(medicineMode) < 0) medicineMode = 'expire_only';
  var fallbackMode = String(merged.fallback_mode || '');
  if (patch && Object.prototype.hasOwnProperty.call(patch, 'fallback_stage') &&
      !Object.prototype.hasOwnProperty.call(patch, 'fallback_mode') &&
      priorityMode !== 'activity_first') {
    fallbackMode = 'stage';
  }
  if (CULTIVATION_FALLBACK_MODES.indexOf(fallbackMode) < 0) {
    fallbackMode = 'weekly';
  }
  // Zero-conflict invariant: activity_first locks fallback_mode to weekly.
  if (priorityMode === 'activity_first') {
    fallbackMode = 'weekly';
  }
  var parsedThreshold = parseInt(merged.activity_threshold, 10);
  var threshold = (Number.isInteger(parsedThreshold) && parsedThreshold >= 0 && parsedThreshold <= 9999)
    ? parsedThreshold
    : defaultThreshold;
  return {
    enabled: !!merged.enabled,
    auto_elite: !!merged.auto_elite,
    priority_mode: priorityMode,
    medicine_mode: medicineMode,
    fallback_mode: fallbackMode,
    fallback_stage: String(merged.fallback_stage || '1-7'),
    activity_threshold: threshold,
  };
}

function cultivationSettings() {
  var settings = cultivationData().settings || {};
  var wctx = cultivationWeeklyContext();
  return cultivationNormalizeSettingsDraft({
    enabled: !!settings.enabled,
    auto_elite: !!settings.auto_elite,
    priority_mode: settings.priority_mode,
    medicine_mode: settings.medicine_mode,
    fallback_mode: settings.fallback_mode,
    fallback_stage: String(settings.fallback_stage || '1-7'),
    activity_threshold: Number.isInteger(wctx.activity_threshold) ? wctx.activity_threshold : 80,
  });
}

function cultivationRedTicket() {
  var rt = cultivationData().red_ticket;
  if (!rt || typeof rt !== 'object') return null;
  return {
    available: !!rt.available,
    balance: Number(rt.balance) || 0,
    source: String(rt.source || 'unknown'),
    scanned_at: String(rt.scanned_at || ''),
  };
}

function cultivationReadyEliteGoals() {
  var goals = cultivationData().goals || [];
  return goals.filter(function(goal) {
    if (!goal || goal.completed || goal.enabled === false) return false;
    var entry = cultivationPlanGoalEntry(goal.id);
    var promo = entry && entry.promotion;
    if (!promo) return false;
    var cur = Number(goal.current_elite);
    var ready = Number(promo.verified_ready_elite) || 0;
    return ready > cur && (ready === 1 || ready === 2);
  });
}

function cultivationRuntime() {
  return cultivationData().runtime || {};
}

function cultivationInventoryVerified() {
  var inventory = cultivationData().inventory || {};
  var status = cultivationInventoryScan();
  return !!inventory.available && status.stale !== true && !status.last_error;
}

function cultivationCurrency() {
  var currency = cultivationData().currency || {};
  return {
    available: !!currency.available,
    balance: Number(currency.balance) || 0,
    source: String(currency.source || (currency.available ? 'manual' : 'unknown')),
    confirmed_at: String(currency.confirmed_at || ''),
    updated_at: String(currency.updated_at || ''),
  };
}

function cultivationCurrencySourceLabel(currency) {
  if (currency.source === 'depot') return '仓库识别';
  if (currency.source === 'manual') return '用户手动临时校正，下次成功仓库识别会覆盖';
  return '未知，请先识别仓库';
}

function cultivationBalanceInputValue() {
  var draft = cultivationState().balanceDraft;
  return draft === undefined || draft === null ? '' : String(draft);
}

function cultivationSetBalance(value) {
  var state = cultivationState();
  state.balanceDraft = String(value === undefined || value === null ? '' : value);
  state.balanceDirty = true;
  if (!cultivationSyncSettingsChrome()) cultivationRenderIfVisible();
  return state.balanceDraft;
}

function cultivationBalanceValue() {
  var raw = cultivationBalanceInputValue().trim();
  if (!raw) return {ok: false, error: '请填写龙门币余额'};
  if (!/^[0-9]+$/.test(raw)) return {ok: false, error: '龙门币余额必须是非负整数'};
  var value = Number(raw);
  if (!isFinite(value) || value < 0 || value > 1000000000000) {
    return {ok: false, error: '龙门币余额超出合理范围'};
  }
  return {ok: true, value: value};
}

function cultivationCatalog() {
  var catalog = cultivationData().catalog || {};
  return {
    operators: catalog.operators || {},
    items: catalog.items || {},
    recipes: catalog.recipes || {},
    stages: catalog.stages || [],
  };
}

function cultivationAvatarHtml(operatorId, name) {
  var id = String(operatorId || '');
  var label = String(name || id);
  return '<img class="cult-avatar" src="/api/cultivation/avatar/' + esc(id) +
    '" alt="' + esc(label) + '" loading="lazy">';
}

function cultivationOperatorEntry(operatorId) {
  return cultivationCatalog().operators[operatorId] || null;
}

function cultivationItemName(itemId) {
  var key = String(itemId === undefined || itemId === null ? '' : itemId);
  var entry = cultivationCatalog().items[key];
  if (entry && entry.name) return entry.name;
  if (CULTIVATION_VIRTUAL_ITEM_NAMES[key]) return CULTIVATION_VIRTUAL_ITEM_NAMES[key];
  return key || '未知材料';
}

function cultivationOperatorName(operatorId, planEntry) {
  var entry = cultivationOperatorEntry(operatorId);
  if (entry && entry.name) return String(entry.name);
  if (planEntry && planEntry.name) return String(planEntry.name);
  return String(operatorId || '未知干员');
}

function cultivationSnapshot() {
  var snapshot = cultivationData().operator_snapshot || {};
  if (Array.isArray(snapshot.own_opers)) return snapshot;
  if (Array.isArray(snapshot.operators)) return snapshot;
  if (snapshot.details && Array.isArray(snapshot.details.own_opers)) {
    return Object.assign({}, snapshot.details, {scanned_at: snapshot.scanned_at || ''});
  }
  return {};
}

function cultivationSnapshotEntry(operatorId) {
  var owners = cultivationSnapshot().own_opers || cultivationSnapshot().operators || [];
  for (var i = 0; i < owners.length; i += 1) {
    if (owners[i] && owners[i].id === operatorId) return owners[i];
  }
  return null;
}

function cultivationMaxLevels(operatorId) {
  var entry = cultivationOperatorEntry(operatorId);
  if (entry && Array.isArray(entry.max_levels) && entry.max_levels.length) {
    return entry.max_levels.map(function(value) { return Number(value); });
  }
  var byRarity = CULTIVATION_DEFAULT_MAX_LEVELS[entry ? Number(entry.rarity) : 0];
  return byRarity || [50, 80, 90];
}

function cultivationLevelCap(operatorId, elite) {
  var levels = cultivationMaxLevels(operatorId);
  var index = Math.max(0, Math.min(Number(elite) || 0, levels.length - 1));
  return levels[index];
}

function cultivationEliteName(elite) {
  return '精英' + (Number(elite) || 0);
}

function cultivationValidateDraft(draft) {
  if (!draft || !draft.operator_id) return ['请选择干员'];
  var errors = [];
  var levels = cultivationMaxLevels(draft.operator_id);
  var currentElite = Number(draft.current_elite);
  var targetElite = Number(draft.target_elite);
  var currentLevel = Number(draft.current_level);
  var targetLevel = Number(draft.target_level);
  if (!Number.isInteger(currentElite) || currentElite < 0 || currentElite >= levels.length) {
    errors.push('当前精英等级无效');
  }
  if (!Number.isInteger(targetElite) || targetElite < 0 || targetElite >= levels.length) {
    errors.push('目标精英等级无效');
  }
  if (!Number.isInteger(currentLevel) || currentLevel < 1) errors.push('当前等级无效');
  if (!Number.isInteger(targetLevel) || targetLevel < 1) errors.push('目标等级无效');
  if (errors.length) return errors;
  if (currentLevel > levels[currentElite]) {
    errors.push('当前等级超过' + cultivationEliteName(currentElite) + '上限 ' + levels[currentElite]);
  }
  if (targetLevel > levels[targetElite]) {
    errors.push('目标等级超过' + cultivationEliteName(targetElite) + '上限 ' + levels[targetElite]);
  }
  if (errors.length) return errors;
  if (targetElite * 1000 + targetLevel <= currentElite * 1000 + currentLevel) {
    errors.push('目标必须高于当前练度');
  }
  return errors;
}

function cultivationSetDraft(draft) {
  cultivationState().draft = draft ? Object.assign({}, draft) : null;
  cultivationState().error = '';
  return cultivationState().draft;
}

function cultivationSetSettings(patch) {
  var state = cultivationState();
  var base = state.settingsDraft || cultivationSettings();
  if (patch && Object.prototype.hasOwnProperty.call(patch, 'activity_threshold')) {
    state.thresholdRaw = String(patch.activity_threshold === undefined || patch.activity_threshold === null ? '' : patch.activity_threshold);
  }
  state.settingsDraft = cultivationNormalizeSettingsDraft(base, patch || {});
  state.settingsDirty = true;
  // Update the unsaved hint and waterfall controls in place: a full repaint would drop input focus.
  if (!cultivationSyncSettingsChrome()) cultivationRenderIfVisible();
  return state.settingsDraft;
}

function cultivationSettingsChrome(state) {
  var dirty = !!state.settingsDirty;
  var balanceDirty = !!state.balanceDirty;
  return {
    settingsTag: dirty ? '设置未保存' : '',
    settingsTagAttr: dirty ? '' : ' style="display:none"',
    settingsNoteAttr: dirty ? '' : ' style="display:none"',
    buttonLabel: dirty ? '保存开关与备用关卡（未保存）' : '保存开关与备用关卡',
    buttonClass: dirty ? 'btn btn-p' : 'btn',
    balanceTag: balanceDirty ? '余额未保存' : '',
    balanceTagAttr: balanceDirty ? '' : ' style="display:none"',
  };
}

function cultivationScheduleFlowHtml(settings) {
  var cfg = cultivationNormalizeSettingsDraft(settings);
  var wctx = cultivationWeeklyContext();
  var rawActName = String(wctx.activity_item_name || '').trim();
  var actItemName = (rawActName && !/^[0-9]+$/.test(rawActName) && rawActName !== 'EXP')
    ? rawActName
    : '活动材料';
  var weeklyStage = String(wctx.effective_stage || '').trim();
  var weeklyLabel = weeklyStage
    ? ('当日周计划关卡 ' + weeklyStage)
    : '当日周计划关卡';
  var arrow = typeof svgIcon === 'function' ? (' ' + svgIcon('arrow', 'icon icon-xs') + ' ') : ' -> ';
  if (!cfg.enabled) {
    return '<b>当前实际执行链路：</b>培养刷取总开关未启用' + arrow + '日常直接按「周计划（' + esc(weeklyLabel) + '）+ 理智药策略」运行。';
  }
  var fallbackTarget = cfg.fallback_mode === 'stage'
    ? ('固定常驻关卡 ' + cfg.fallback_stage)
    : weeklyLabel;
  var medDesc = cfg.medicine_mode === 'cultivation_all'
    ? '理智药档位：吃全部可用理智药速刷开放缺口（转入兜底后停吃非临期药）'
    : (cfg.medicine_mode === 'strict_none'
      ? '理智药档位：全程严格禁药（仅消耗自然理智）'
      : '理智药档位：平时仅自然理智；02:00 临期场次自然理智不够刷培养时用临期药补齐，余下临期药转刷兜底');
  if (cfg.priority_mode === 'activity_first') {
    var actStage = wctx.is_activity_stage && weeklyStage ? weeklyStage : '当日周计划限时活动关';
    return '<b>当前实际执行链路：</b>1. 先刷 ' + esc(actStage) + ' 保底凑满 ' + esc(actItemName) + ' 阈值（' +
      cfg.activity_threshold + '）' + arrow + '2. 再刷当日开放的培养缺口' + arrow + '3. 剩余理智与临期药回落 ' +
      esc(weeklyLabel) + '（' + esc(medDesc) + '）。';
  }
  return '<b>当前实际执行链路：</b>1. 优先刷当日开放的培养缺口' + arrow + '2. 目标齐备或本未开放时，剩余理智与余下临期药刷「' +
    esc(fallbackTarget) + '」（' + esc(medDesc) + '）。';
}

function renderCultivationScheduleWaterfall(rawSettings) {
  var settings = cultivationNormalizeSettingsDraft(rawSettings || cultivationSettings());
  var enabled = !!settings.enabled;
  var isActFirst = settings.priority_mode === 'activity_first';
  var wctx = cultivationWeeklyContext();
  var rawActName = String(wctx.activity_item_name || '').trim();
  var actItemName = (rawActName && !/^[0-9]+$/.test(rawActName) && rawActName !== 'EXP')
    ? rawActName
    : '活动材料';
  var disAll = enabled ? '' : ' disabled';
  var disStageOpt = (!enabled || isActFirst) ? ' disabled' : '';
  var disStageSelect = (!enabled || isActFirst || settings.fallback_mode !== 'stage') ? ' disabled' : '';
  var disThreshold = (!enabled || !isActFirst) ? ' disabled' : '';

  var stockNote = '';
  if (wctx.is_activity_stage && wctx.effective_stage) {
    var invText = (typeof wctx.activity_inventory === 'number')
      ? ('当前库存 ' + wctx.activity_inventory + ' / ' + settings.activity_threshold)
      : '库存待识别仓库后确认';
    stockNote = '<span class="cult-tag is-craft" style="margin-left:6px">' +
      esc(wctx.effective_stage + ' · ' + actItemName + '（' + invText + '）') + '</span>';
  } else {
    stockNote = '<span class="cult-tag" style="margin-left:6px">当日周计划暂无开放限时活动关（自动跳过前置保底）</span>';
  }

  var weeklyPreview = '';
  if (wctx.available && wctx.effective_stage) {
    var dayPrefix = wctx.weekday_label ? (wctx.weekday_label + ' · ') : '';
    var actTag = wctx.is_activity_stage
      ? ('限时活动 · ' + actItemName +
         (typeof wctx.activity_inventory === 'number' ? (' ' + wctx.activity_inventory + '/' + settings.activity_threshold) : '') +
         (wctx.base_stage && wctx.base_stage !== wctx.effective_stage ? (' · 活动结束后回落 ' + wctx.base_stage) : ''))
      : '常驻关卡';
    weeklyPreview = '当日解析：<b>' + esc(dayPrefix + wctx.effective_stage) + '</b>（' + esc(actTag) + '）';
  } else {
    weeklyPreview = '当日解析：<b>自动跟随周计划配置</b>（未匹配关卡时安全回落 ' + esc(settings.fallback_stage || '1-7') + '）';
  }

  var expCount = Number(wctx.expiring_medicine_count) || 0;
  var totalMedCount = Number(wctx.total_medicine_count) || 0;
  var expHint = expCount > 0
    ? '<span class="cult-tag is-craft">监测到 ' + expCount + ' 瓶临期理智药（下一 02:00 场次自动清药）</span>'
    : (totalMedCount > 0
      ? '<span class="cult-tag">已记录 ' + totalMedCount + ' 瓶理智药（尚未进入临期窗口）</span>'
      : '');

  return '<div class="cult-sched-wrap' + (enabled ? '' : ' is-off') + '">' +
    '<div class="cult-sched-head">' +
      '<div class="cult-sched-title">刷取调度与备用关卡策略（三段无冲突流水线 · 互斥项前端自动锁定）</div>' +
      '<span class="cult-tag' + (enabled ? ' is-ready' : '') + '">' +
        (enabled ? '培养接管已开启' : '未开启培养刷取（子开关已锁定，按周计划执行）') +
      '</span>' +
    '</div>' +
    '<div class="cult-sched-grid">' +
      '<div class="cult-sched-step">' +
        '<div class="cult-sched-step-title"><span class="cult-sched-num">1</span>主线刷取优先级</div>' +
        '<label class="cult-sched-opt' + (settings.priority_mode === 'cultivation_first' ? ' is-active' : '') +
          (!enabled ? ' is-disabled' : '') + '">' +
          '<input type="radio" id="cultPriorityCult" name="cultPriorityMode" value="cultivation_first"' +
            (settings.priority_mode === 'cultivation_first' ? ' checked' : '') + disAll +
            ' onchange="cultivationSetSettings({priority_mode:\'cultivation_first\'})">' +
          '<div class="cult-sched-opt-body">' +
            '<div class="cult-sched-opt-title">培养缺口优先（默认推荐）</div>' +
            '<div class="cult-sched-opt-sub">先刷当日开放的培养材料/芯片/红票/经验金币；全齐或未开放时转入第 3 步兜底关卡。</div>' +
          '</div>' +
        '</label>' +
        '<label class="cult-sched-opt' + (isActFirst ? ' is-active' : '') +
          (!enabled ? ' is-disabled' : '') + '">' +
          '<input type="radio" id="cultPriorityAct" name="cultPriorityMode" value="activity_first"' +
            (isActFirst ? ' checked' : '') + disAll +
            ' onchange="cultivationSetSettings({priority_mode:\'activity_first\'})">' +
          '<div class="cult-sched-opt-body">' +
            '<div class="cult-sched-opt-title">限时活动优先 · 保上限</div>' +
            '<div class="cult-sched-opt-sub">当日周计划活动材料未达上限时先刷满上限，再刷培养缺口；兜底自动锁定跟随周计划。</div>' +
            '<div style="margin-top:6px;display:flex;align-items:center;gap:6px;flex-wrap:wrap">' +
              '<span>活动保底上限：</span>' +
              '<input id="cultThreshold" type="number" min="0" max="9999" step="1" style="width:76px;padding:3px 6px" value="' +
                esc(String(settings.activity_threshold)) + '"' + disThreshold +
                ' oninput="cultivationSetSettings({activity_threshold:this.value})"' +
                ' onchange="cultivationSetSettings({activity_threshold:this.value})">' +
              stockNote +
            '</div>' +
          '</div>' +
        '</label>' +
      '</div>' +

      '<div class="cult-sched-step">' +
        '<div class="cult-sched-step-title"><span class="cult-sched-num">2</span>理智药使用策略（永不碎源石）</div>' +
        '<label class="cult-sched-opt' + (settings.medicine_mode === 'expire_only' ? ' is-active' : '') +
          (!enabled ? ' is-disabled' : '') + '">' +
          '<input type="radio" id="cultMedExpire" name="cultMedicineMode" value="expire_only"' +
            (settings.medicine_mode === 'expire_only' ? ' checked' : '') + disAll +
            ' onchange="cultivationSetSettings({medicine_mode:\'expire_only\'})">' +
          '<div class="cult-sched-opt-body">' +
            '<div class="cult-sched-opt-title">仅临期清药 · 平时自然理智 ' + expHint + '</div>' +
            '<div class="cult-sched-opt-sub">无药快过期时只花自然理智；临期场次培养先耗尽自然理智，不够用临期药补刷，够了余下临期药转刷兜底关卡。</div>' +
          '</div>' +
        '</label>' +
        '<label class="cult-sched-opt' + (settings.medicine_mode === 'cultivation_all' ? ' is-active' : '') +
          (!enabled ? ' is-disabled' : '') + '">' +
          '<input type="radio" id="cultMedAll" name="cultMedicineMode" value="cultivation_all"' +
            (settings.medicine_mode === 'cultivation_all' ? ' checked' : '') + disAll +
            ' onchange="cultivationSetSettings({medicine_mode:\'cultivation_all\'})">' +
          '<div class="cult-sched-opt-body">' +
            '<div class="cult-sched-opt-title">速刷培养：吃全部可用理智药</div>' +
            '<div class="cult-sched-opt-sub">吃库存全部可用理智药加速刷齐开放缺口；当开放缺口刷齐转入兜底后自动停吃非临期药。</div>' +
          '</div>' +
        '</label>' +
        '<label class="cult-sched-opt' + (settings.medicine_mode === 'strict_none' ? ' is-active' : '') +
          (!enabled ? ' is-disabled' : '') + '">' +
          '<input type="radio" id="cultMedNone" name="cultMedicineMode" value="strict_none"' +
            (settings.medicine_mode === 'strict_none' ? ' checked' : '') + disAll +
            ' onchange="cultivationSetSettings({medicine_mode:\'strict_none\'})">' +
          '<div class="cult-sched-opt-body">' +
            '<div class="cult-sched-opt-title">严格禁药：全程仅自然理智</div>' +
            '<div class="cult-sched-opt-sub">培养与兜底全程禁用理智药，并双向同步关闭「周计划」页理智药开关。</div>' +
          '</div>' +
        '</label>' +
      '</div>' +

      '<div class="cult-sched-step">' +
        '<div class="cult-sched-step-title"><span class="cult-sched-num">3</span>备用关卡与剩余理智兜底去向</div>' +
        '<label class="cult-sched-opt' + (settings.fallback_mode === 'weekly' ? ' is-active' : '') +
          (!enabled ? ' is-disabled' : '') + '">' +
          '<input type="radio" id="cultFallbackWeekly" name="cultFallbackMode" value="weekly"' +
            (settings.fallback_mode === 'weekly' ? ' checked' : '') + disAll +
            ' onchange="cultivationSetSettings({fallback_mode:\'weekly\'})">' +
          '<div class="cult-sched-opt-body">' +
            '<div class="cult-sched-opt-title">跟随当日周计划 / 日常配置（默认推荐）</div>' +
            '<div class="cult-sched-opt-sub">目标关卡未开放或目标已齐备时，自动落回你配置的当日周计划关卡（含限时活动关）。</div>' +
            '<div class="cult-sched-preview">' + weeklyPreview +
              ' <button type="button" class="btn" style="padding:2px 8px;font-size:11px;margin-left:4px" onclick="if(typeof go===\'function\')go(\'weekly\')">去周计划编辑</button>' +
            '</div>' +
          '</div>' +
        '</label>' +
        '<div class="cult-sched-opt' + (settings.fallback_mode === 'stage' ? ' is-active' : '') +
          ((!enabled || isActFirst) ? ' is-disabled' : '') + '">' +
          '<input type="radio" id="cultFallbackStage" name="cultFallbackMode" value="stage"' +
            (settings.fallback_mode === 'stage' ? ' checked' : '') + disStageOpt +
            ' onchange="cultivationSetSettings({fallback_mode:\'stage\'})">' +
          '<div class="cult-sched-opt-body">' +
            '<div class="cult-sched-opt-title">' +
              '<span>指定固定常驻备用关卡</span>' +
              (isActFirst ? '<span class="cult-tag">已由「限时活动优先」自动锁定为跟随周计划</span>' : '') +
            '</div>' +
            '<div class="cult-sched-opt-sub">忽略周计划，固定刷下方选定的常驻备用关卡：</div>' +
            '<div style="margin-top:5px">' +
              '<select id="cultFallback" onchange="cultivationSetSettings({fallback_mode:\'stage\', fallback_stage:this.value})"' +
                disStageSelect + '>' + cultivationStageOptions(settings.fallback_stage) + '</select>' +
            '</div>' +
          '</div>' +
        '</div>' +
      '</div>' +
    '</div>' +
    '<div class="cult-sched-flow" id="cultScheduleFlow">' + cultivationScheduleFlowHtml(settings) + '</div>' +
  '</div>';
}

function cultivationSyncSettingsChrome() {
  if (typeof document === 'undefined' || typeof document.getElementById !== 'function') {
    return false;
  }
  var state = cultivationState();
  var draft = cultivationNormalizeSettingsDraft(state.settingsDraft || cultivationSettings());
  var isActFirst = draft.priority_mode === 'activity_first';
  var chrome = cultivationSettingsChrome(state);
  var button = document.getElementById('cultSettingsSave');
  var tag = document.getElementById('cultSettingsDirtyTag');
  var note = document.getElementById('cultSettingsNote');
  var balanceTag = document.getElementById('cultBalanceDirtyTag');
  var scheduleMount = document.getElementById('cultScheduleMount');
  if (button) {
    button.textContent = chrome.buttonLabel;
    button.className = chrome.buttonClass + ' btn-sm';
  }
  if (tag) {
    tag.textContent = chrome.settingsTag;
    if (tag.style) tag.style.display = chrome.settingsTagAttr ? 'none' : '';
  }
  if (note && note.style) note.style.display = chrome.settingsNoteAttr ? 'none' : '';
  if (balanceTag) {
    balanceTag.textContent = chrome.balanceTag;
    if (balanceTag.style) balanceTag.style.display = chrome.balanceTagAttr ? 'none' : '';
  }
  var activeId = (document.activeElement && document.activeElement.id) ? String(document.activeElement.id) : '';
  if (scheduleMount && activeId !== 'cultThreshold') {
    scheduleMount.innerHTML = renderCultivationScheduleWaterfall(draft);
  } else {
    var flowEl = document.getElementById('cultScheduleFlow');
    if (flowEl) flowEl.innerHTML = cultivationScheduleFlowHtml(draft);
  }
  var syncPairs = [
    ['cultEnabled', draft.enabled, false],
    ['cultAutoElite', draft.auto_elite, false],
    ['cultPriorityCult', draft.priority_mode === 'cultivation_first', !draft.enabled],
    ['cultPriorityAct', isActFirst, !draft.enabled],
    ['cultMedExpire', draft.medicine_mode === 'expire_only', !draft.enabled],
    ['cultMedAll', draft.medicine_mode === 'cultivation_all', !draft.enabled],
    ['cultMedNone', draft.medicine_mode === 'strict_none', !draft.enabled],
    ['cultFallbackWeekly', draft.fallback_mode === 'weekly', !draft.enabled],
    ['cultFallbackStage', draft.fallback_mode === 'stage', !draft.enabled || isActFirst],
  ];
  syncPairs.forEach(function(row) {
    var el = document.getElementById(row[0]);
    if (!el) return;
    el.checked = !!row[1];
    el.disabled = !!row[2];
  });
  var threshEl = document.getElementById('cultThreshold');
  if (threshEl) {
    threshEl.disabled = !draft.enabled || !isActFirst;
    if (activeId !== 'cultThreshold') threshEl.value = String(draft.activity_threshold);
  }
  var fbSelect = document.getElementById('cultFallback');
  if (fbSelect) {
    fbSelect.disabled = !draft.enabled || isActFirst || draft.fallback_mode !== 'stage';
    fbSelect.value = String(draft.fallback_stage || '1-7');
  }
  return !!(button || tag || note || balanceTag || scheduleMount);
}

function cultivationPickOperator(operatorId) {
  var state = cultivationState();
  var entry = cultivationOperatorEntry(operatorId) || {};
  var snapshot = cultivationSnapshotEntry(operatorId);
  var levels = cultivationMaxLevels(operatorId);
  var currentElite = snapshot ? Number(snapshot.elite) || 0 : 0;
  var currentLevel = snapshot ? Number(snapshot.level) || 1 : 1;
  var targetElite = Math.min(currentElite + 1, levels.length - 1);
  state.draft = {
    id: '',
    operator_id: operatorId,
    operator_name: entry.name || (snapshot && snapshot.name) || operatorId,
    rarity: entry.rarity || (snapshot && snapshot.rarity) || 0,
    current_elite: currentElite,
    current_level: currentLevel,
    target_elite: targetElite,
    target_level: levels[targetElite],
    snapshot_at: snapshot ? String(cultivationSnapshot().scanned_at || '') : '',
    from_snapshot: !!snapshot,
  };
  state.operatorOpen = false;
  state.operatorQuery = '';
  state.error = '';
  // The draft form replaces the picker, so the page must repaint here.
  cultivationRenderIfVisible();
  return state.draft;
}

function cultivationEditGoal(goalId) {
  var goals = cultivationData().goals || [];
  for (var i = 0; i < goals.length; i += 1) {
    if (goals[i] && goals[i].id === goalId) {
      cultivationSetDraft(Object.assign({}, goals[i], {snapshot_at: '', from_snapshot: false}));
      if (S.page === 'cultivation') render();
      return cultivationState().draft;
    }
  }
  return null;
}

function cultivationApplySnapshot() {
  var state = cultivationState();
  if (!state.draft || !state.draft.operator_id) return false;
  var snapshot = cultivationSnapshotEntry(state.draft.operator_id);
  if (!snapshot) {
    state.error = '最近一次干员扫描里没有这名干员，请手动填写当前练度';
    return false;
  }
  state.draft.current_elite = Number(snapshot.elite) || 0;
  state.draft.current_level = Number(snapshot.level) || 1;
  state.draft.snapshot_at = String(cultivationSnapshot().scanned_at || '');
  state.draft.from_snapshot = true;
  state.error = '';
  if (S.page === 'cultivation') render();
  return true;
}

function cultivationDraftField(field, value) {
  var state = cultivationState();
  if (!state.draft) return;
  var numeric = ['current_elite', 'current_level', 'target_elite', 'target_level'];
  state.draft[field] = numeric.indexOf(field) >= 0 ? Number(value) : value;
  if (field === 'target_elite') {
    var cap = cultivationLevelCap(state.draft.operator_id, state.draft.target_elite);
    if (!(Number(state.draft.target_level) > 0) || Number(state.draft.target_level) > cap) {
      state.draft.target_level = cap;
    }
  }
  // Level text inputs keep focus: only elite changes rebuild the form.
  if ((field === 'current_elite' || field === 'target_elite') && S.page === 'cultivation') render();
}

function cultivationCancelDraft() {
  cultivationSetDraft(null);
  if (S.page === 'cultivation') render();
}

function cultivationIsRealDomNode(node) {
  return !!(node && typeof node.nodeType === 'number' && node.nodeType === 1);
}

function cultivationSyncOperatorPickerDom() {
  if (typeof document === 'undefined' || typeof document.getElementById !== 'function') {
    return false;
  }
  var mount = document.getElementById('cultOperatorPickerMount');
  if (!cultivationIsRealDomNode(mount)) return false;
  mount.innerHTML = cultivationPickerList(cultivationOperatorScan());
  return true;
}

function cultivationSearchOperators(query) {
  var state = cultivationState();
  state.operatorQuery = String(query || '');
  state.operatorOpen = !!state.operatorQuery.trim();
  state.activeSearchId = state.operatorOpen ? 'cultOperatorSearch' : '';
  if (S.page === 'cultivation') {
    if (!cultivationSyncOperatorPickerDom()) cultivationRenderIfVisible();
  }
}

// Game-facing profession labels; the catalog only stores the enum.
var CULTIVATION_PROFESSIONS = [
  ['PIONEER', '先锋'], ['WARRIOR', '近卫'], ['TANK', '重装'], ['SNIPER', '狙击'],
  ['CASTER', '术师'], ['MEDIC', '医疗'], ['SUPPORT', '辅助'], ['SPECIAL', '特种'],
];

function cultivationProfessionLabel(code) {
  var key = String(code || '');
  for (var i = 0; i < CULTIVATION_PROFESSIONS.length; i += 1) {
    if (CULTIVATION_PROFESSIONS[i][0] === key) return CULTIVATION_PROFESSIONS[i][1];
  }
  return key || '未知职业';
}

function cultivationPicker() {
  var state = cultivationState();
  if (!state.picker) {
    state.picker = {profession: '', rarity: '', elite: '', hideMaxed: false, showAll: false};
  }
  return state.picker;
}

function cultivationSetFilters(patch) {
  var state = cultivationState();
  var picker = cultivationPicker();
  Object.keys(patch || {}).forEach(function(key) {
    if (key === 'query') {
      state.operatorQuery = String(patch.query === undefined || patch.query === null ? '' : patch.query);
      return;
    }
    picker[key] = patch[key];
  });
  if (Object.prototype.hasOwnProperty.call(patch || {}, 'query')) {
    state.operatorOpen = !!String(state.operatorQuery || '').trim();
    state.activeSearchId = state.operatorOpen ? 'cultOperatorSearch' : '';
  }
  if (!cultivationSyncOperatorPickerDom()) cultivationRenderIfVisible();
  return picker;
}

// snapshot_status is authoritative when present; otherwise fall back to the raw
// snapshot fields and say the freshness is unconfirmed instead of claiming 最新.
function cultivationOperatorScan() {
  var status = (cultivationData().snapshot_status || {}).operators || null;
  var snapshot = cultivationData().operator_snapshot || {};
  var owned = Array.isArray(snapshot.own_opers) ? snapshot.own_opers : null;
  var allOpers = Array.isArray(snapshot.all_opers) ? snapshot.all_opers : null;
  if (status) {
    return {
      available: !!status.available,
      scanned_at: String(status.scanned_at || ''),
      stale: !!status.stale,
      last_error: String(status.last_error || ''),
      known: true,
      owned: owned,
      allOpers: allOpers,
    };
  }
  return {
    available: !!owned && !!snapshot.scanned_at,
    scanned_at: String(snapshot.scanned_at || ''),
    stale: null,
    last_error: '',
    known: false,
    owned: owned,
    allOpers: allOpers,
  };
}

function cultivationInventoryScan() {
  var status = (cultivationData().snapshot_status || {}).inventory || null;
  var inventory = cultivationData().inventory || {};
  if (status) {
    return {
      available: !!status.available,
      scanned_at: String(status.scanned_at || ''),
      stale: !!status.stale,
      last_error: String(status.last_error || ''),
      known: true,
    };
  }
  return {
    available: !!inventory.available,
    scanned_at: String(inventory.scanned_at || ''),
    stale: null,
    last_error: '',
    known: false,
  };
}

function cultivationFormatTime(raw) {
  var text = String(raw || '').trim();
  if (!text) return '';
  if (!/^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})$/i.test(text)) {
    return text;
  }
  var normalized = text
    .replace(' ', 'T')
    .replace(/([+-]\d{2})(\d{2})$/, '$1:$2');
  var ms = Date.parse(normalized);
  if (!isFinite(ms)) return text;
  var bj = new Date(ms + 8 * 3600 * 1000);
  var pad = function(n) { return n < 10 ? ('0' + n) : String(n); };
  return bj.getUTCFullYear() + '-' + pad(bj.getUTCMonth() + 1) + '-' + pad(bj.getUTCDate()) +
    ' ' + pad(bj.getUTCHours()) + ':' + pad(bj.getUTCMinutes()) + ':' + pad(bj.getUTCSeconds());
}

function cultivationParseIsoMs(raw) {
  var text = String(raw || '').trim();
  if (!text) return NaN;
  if (/^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})$/i.test(text)) {
    var normalized = text
      .replace(' ', 'T')
      .replace(/([+-]\d{2})(\d{2})$/, '$1:$2');
    return Date.parse(normalized);
  }
  if (/^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}$/.test(text)) {
    return Date.parse(text.replace(' ', 'T') + '+08:00');
  }
  return NaN;
}

function cultivationFormatTimeShort(raw, nowMs) {
  var full = cultivationFormatTime(raw);
  if (!full) return '';
  var m = full.match(/^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}):\d{2}$/);
  if (!m) return full;
  var refMs = (typeof nowMs === 'number' && isFinite(nowMs)) ? nowMs : Date.now();
  var bjNow = new Date(refMs + 8 * 3600 * 1000);
  var pad = function(n) { return n < 10 ? ('0' + n) : String(n); };
  var todayKey = bjNow.getUTCFullYear() + '-' + pad(bjNow.getUTCMonth() + 1) + '-' + pad(bjNow.getUTCDate());
  if (m[1] === todayKey) return m[2];
  return m[1].slice(5) + ' ' + m[2];
}

function cultivationFormatTimeHHMM(raw) {
  var full = cultivationFormatTime(raw);
  if (!full) return '';
  var m = full.match(/(\d{2}:\d{2}):\d{2}$/);
  return m ? m[1] : full;
}

function cultivationFormatCountdown(targetIso, mode, nowMs) {
  var targetMs = cultivationParseIsoMs(targetIso);
  if (!isFinite(targetMs)) return '';
  var refMs = (typeof nowMs === 'number' && isFinite(nowMs)) ? nowMs : Date.now();
  var diffSec = Math.floor((targetMs - refMs) / 1000);
  if (diffSec <= 0) {
    return mode === 'wake' ? '已到唤醒窗口，待调度巡检' : '已到预计完工时间';
  }
  var hrs = Math.floor(diffSec / 3600);
  var mins = Math.floor((diffSec % 3600) / 60);
  var secs = diffSec % 60;
  var pad = function(n) { return n < 10 ? ('0' + n) : String(n); };
  var hms = pad(hrs) + ':' + pad(mins) + ':' + pad(secs);
  return mode === 'wake' ? ('距唤醒 ' + hms) : ('剩余 ' + hms);
}

function cultivationCatalogSummary() {
  var raw = cultivationData().catalog || {};
  var ops = raw.operators || {};
  var count = Object.keys(ops).length;
  var commit = String(((raw.source || {}).commit) || '').trim();
  var shortCommit = commit ? commit.slice(0, 8) : '';
  return {count: count, commit: commit, shortCommit: shortCommit};
}

function cultivationScanFreshness(info) {
  if (info.stale === true) return '已过期';
  if (info.stale === false) return '有效';
  return '时效未确认';
}

function cultivationOwnedEntries(scan) {
  var catalog = cultivationCatalog().operators;
  return (scan.owned || []).map(function(entry) {
    var inCatalog = !!catalog[entry.id];
    var meta = catalog[entry.id] || {};
    var rarity = Number(meta.rarity || entry.rarity) || 0;
    var levels = inCatalog
      ? cultivationMaxLevels(entry.id)
      : (CULTIVATION_DEFAULT_MAX_LEVELS[rarity] || [50, 80, 90]);
    var elite = Number(entry.elite) || 0;
    var level = Number(entry.level) || 0;
    return {
      id: entry.id,
      name: meta.name || entry.name || entry.id,
      rarity: rarity,
      profession: String(meta.profession || ''),
      elite: elite,
      level: level,
      levels: levels,
      maxed: elite >= levels.length - 1 && level >= levels[levels.length - 1],
      phaseMaxed: level >= levels[Math.min(elite, levels.length - 1)],
      owned: true,
      inCatalog: inCatalog,
    };
  });
}

function cultivationIndexEntries(scan) {
  var operators = cultivationCatalog().operators;
  var owned = {};
  (scan.owned || []).forEach(function(entry) { if (entry && entry.id) owned[entry.id] = entry; });
  var seen = {};
  var entries = Object.keys(operators).map(function(operatorId) {
    seen[operatorId] = true;
    var meta = operators[operatorId] || {};
    var own = owned[operatorId];
    var levels = cultivationMaxLevels(operatorId);
    var elite = own ? Number(own.elite) || 0 : null;
    var level = own ? Number(own.level) || 0 : null;
    return {
      id: operatorId,
      name: meta.name || operatorId,
      rarity: Number(meta.rarity) || 0,
      profession: String(meta.profession || ''),
      elite: elite,
      level: level,
      levels: levels,
      maxed: own ? (elite >= levels.length - 1 && level >= levels[levels.length - 1]) : false,
      phaseMaxed: own ? (level >= levels[Math.min(elite, levels.length - 1)]) : false,
      owned: !!own,
      ownershipKnown: !!scan.available,
      inCatalog: true,
    };
  });
  var extras = [].concat(scan.owned || [], scan.allOpers || []);
  extras.forEach(function(raw) {
    if (!raw || !raw.id || seen[raw.id]) return;
    seen[raw.id] = true;
    var own = owned[raw.id] || null;
    var rarity = Number((own && own.rarity) || raw.rarity) || 0;
    var levels = CULTIVATION_DEFAULT_MAX_LEVELS[rarity] || [50, 80, 90];
    var elite = own ? Number(own.elite) || 0 : null;
    var level = own ? Number(own.level) || 0 : null;
    entries.push({
      id: raw.id,
      name: String((own && own.name) || raw.name || raw.id),
      rarity: rarity,
      profession: '',
      elite: elite,
      level: level,
      levels: levels,
      maxed: own ? (elite >= levels.length - 1 && level >= levels[levels.length - 1]) : false,
      phaseMaxed: own ? (level >= levels[Math.min(elite, levels.length - 1)]) : false,
      owned: !!own,
      ownershipKnown: !!scan.available,
      inCatalog: false,
    });
  });
  return entries;
}

function cultivationFilterEntries(entries) {
  var state = cultivationState();
  var picker = cultivationPicker();
  var query = String(state.operatorQuery || '').trim();
  return entries.filter(function(entry) {
    if (query && entry.name.indexOf(query) < 0 && entry.id.indexOf(query) < 0) return false;
    if (picker.profession && entry.profession !== picker.profession) return false;
    if (picker.rarity && String(entry.rarity) !== String(picker.rarity)) return false;
    if (picker.elite !== '' && String(entry.elite) !== String(picker.elite)) return false;
    if (picker.hideMaxed && entry.maxed) return false;
    return true;
  }).sort(function(left, right) {
    return right.rarity - left.rarity || String(left.name).localeCompare(String(right.name), 'zh-Hans-CN');
  });
}

function cultivationPickerCard(entry) {
  var tags = '';
  var missingCatalog = entry.inCatalog === false;
  if (missingCatalog) tags += '<span class="cult-tag">目录待更新</span>';
  if (entry.maxed) tags += '<span class="cult-tag is-ready">已满级</span>';
  if (entry.phaseMaxed && !entry.maxed) tags += '<span class="cult-tag">本阶段满级</span>';
  if (!entry.owned && entry.ownershipKnown) tags += '<span class="cult-tag">未拥有</span>';
  if (!entry.owned && entry.ownershipKnown === false) {
    tags += '<span class="cult-tag">未确认是否拥有</span>';
  }
  var levelText = entry.elite === null
    ? '未扫描，无练度数据'
    : '精英' + entry.elite + ' ' + entry.level + '级';
  var pickable = !missingCatalog && (entry.owned || entry.ownershipKnown === false);
  var action = pickable
    ? ' onclick="cultivationPickOperator(\'' + esc(entry.id) + '\')"'
    : (missingCatalog
      ? ' disabled title="培养目录暂未收录该干员，请先点击“更新 MAA”同步最新目录"'
      : ' disabled title="未拥有，无法选择"');
  return '<button class="cult-pick-card"' + action + '>' +
      '<div class="cult-pick-head">' +
        cultivationAvatarHtml(entry.id, entry.name) +
        '<div class="cult-pick-info"><div class="cult-pick-title-row"><span class="cult-pick-name">' + esc(entry.name) + '</span>' + tags + '</div>' +
        '<div class="cult-pick-meta">' + esc(entry.rarity + '星 · ' + cultivationProfessionLabel(entry.profession)) + '</div>' +
        '<div class="cult-pick-meta">' + esc(levelText) + '</div></div>' +
      '</div>' +
    '</button>';
}

function cultivationPickerControls(scan) {
  var state = cultivationState();
  var picker = cultivationPicker();
  var present = {};
  Object.keys(cultivationCatalog().operators).forEach(function(operatorId) {
    var code = (cultivationCatalog().operators[operatorId] || {}).profession;
    if (code) present[code] = true;
  });
  var professionOptions = ['<option value=""' + (picker.profession ? '' : ' selected') + '>全部职业</option>'];
  CULTIVATION_PROFESSIONS.forEach(function(pair) {
    if (!present[pair[0]] && picker.profession !== pair[0]) return;
    professionOptions.push('<option value="' + esc(pair[0]) + '"' +
      (picker.profession === pair[0] ? ' selected' : '') + '>' + esc(pair[1]) + '</option>');
  });
  var rarityOptions = ['<option value=""' + (picker.rarity ? '' : ' selected') + '>全部星级</option>'];
  [6, 5, 4, 3, 2, 1].forEach(function(rarity) {
    rarityOptions.push('<option value="' + rarity + '"' +
      (String(picker.rarity) === String(rarity) ? ' selected' : '') + '>' + rarity + '星</option>');
  });
  var eliteOptions = ['<option value=""' + (picker.elite === '' ? ' selected' : '') + '>全部精英阶段</option>'];
  [0, 1, 2].forEach(function(elite) {
    eliteOptions.push('<option value="' + elite + '"' +
      (String(picker.elite) === String(elite) ? ' selected' : '') + '>' + cultivationEliteName(elite) + '</option>');
  });
  return '<div class="cult-toolbar">' +
      '<div class="cult-field"><label>搜索名称</label>' +
        '<input id="cultOperatorSearch" type="search" value="' + esc(state.operatorQuery || '') + '" ' +
        'placeholder="输入干员名称" oninput="cultivationSearchOperators(this.value)"></div>' +
      '<div class="cult-field"><label>职业</label>' +
        '<select id="cultProfession" onchange="cultivationSetFilters({profession:this.value})">' +
        professionOptions.join('') + '</select></div>' +
      '<div class="cult-field"><label>星级</label>' +
        '<select id="cultRarity" onchange="cultivationSetFilters({rarity:this.value})">' +
        rarityOptions.join('') + '</select></div>' +
      '<div class="cult-field"><label>精英阶段</label>' +
        '<select id="cultElite" onchange="cultivationSetFilters({elite:this.value})">' +
        eliteOptions.join('') + '</select></div>' +
      '<label class="cult-switch"><input type="checkbox" id="cultHideMaxed" ' +
        (picker.hideMaxed ? 'checked' : '') +
        ' onchange="cultivationSetFilters({hideMaxed:this.checked})"><span>隐藏已满级</span></label>' +
      '<label class="cult-switch"><input type="checkbox" id="cultShowAll" ' +
        (picker.showAll ? 'checked' : '') +
        ' onchange="cultivationSetFilters({showAll:this.checked})"><span>显示全图鉴（含未拥有）</span></label>' +
    '</div>';
}

function cultivationPickerList(scan) {
  var picker = cultivationPicker();
  if (!scan.available && !picker.showAll) {
    return '<div class="cult-empty">尚未进行干员扫描：开始刷取前会先复核实际练度和库存。' +
      '你可以打开“显示全图鉴（含未拥有）”先添加目标；未确认是否拥有或未拥有的目标不会盲刷。</div>';
  }
  var entries = cultivationFilterEntries(
    picker.showAll ? cultivationIndexEntries(scan) : cultivationOwnedEntries(scan)
  );
  if (!entries.length) {
    return '<div class="cult-empty">没有符合筛选条件的干员。</div>';
  }
  return '<div class="cult-picker">' + entries.map(cultivationPickerCard).join('') + '</div>';
}

function cultivationPlanGoalEntry(goalId) {
  var plan = cultivationData().plan || {};
  var entries = Array.isArray(plan.goals) ? plan.goals : [];
  for (var i = 0; i < entries.length; i += 1) {
    if (entries[i] && entries[i].id === goalId) return entries[i];
  }
  return null;
}

function cultivationCraftName(craft) {
  craft = craft || {};
  return craft.name || cultivationItemName(craft.item_id || craft.id);
}

function cultivationCraftAmount(craft) {
  craft = craft || {};
  var candidates = [craft.quantity, craft.produced, craft.count];
  for (var i = 0; i < candidates.length; i += 1) {
    var value = Number(candidates[i]);
    if (isFinite(value) && value > 0) return value;
  }
  var crafts = Number(craft.craft_count);
  if (isFinite(crafts) && crafts > 0) {
    var output = Number(craft.output_count);
    return crafts * (isFinite(output) && output > 0 ? output : 1);
  }
  return 0;
}

function cultivationCraftStation(craft) {
  var station = (craft || {}).station;
  if (!station) return '';
  var raw = typeof station === 'string'
    ? station
    : String(station.name || station.label || station.station || station.kind || '');
  var lower = raw.toLowerCase();
  if (lower === 'manufacture') return '制造站';
  if (lower === 'workshop') return '加工站';
  return raw;
}

function cultivationCraftInputs(craft) {
  var inputs = (craft || {}).inputs || {};
  var batches = Number((craft || {}).craft_count);
  if (!isFinite(batches) || batches < 1) batches = 1;
  var parts = [];
  Object.keys(inputs).forEach(function(itemId) {
    var perCraft = Number(inputs[itemId]) || 0;
    if (perCraft > 0) {
      // inputs are per craft; show the whole-plan consumption.
      parts.push(cultivationItemName(itemId) + ' ×' + (perCraft * batches));
    }
  });
  return parts;
}

function cultivationCraftBatches(craft) {
  var batches = Number((craft || {}).craft_count);
  return isFinite(batches) && batches > 0 ? batches : 0;
}

function cultivationGoalMissing(goalId) {
  var plan = cultivationData().plan || {};
  var goal = (cultivationData().goals || []).find(function(item) {
    return item && item.id === goalId;
  });
  if (goal && goal.completed) return [];
  var entry = cultivationPlanGoalEntry(goalId);
  var missing = entry ? (entry.missing || {}) : (plan.missing || {});
  return Object.keys(missing).map(function(itemId) {
    return {name: cultivationItemName(itemId), count: Number(missing[itemId]) || 0};
  }).filter(function(entry) { return entry.count > 0; });
}

function cultivationGoalCrafts(goalId) {
  var plan = cultivationData().plan || {};
  var entry = cultivationPlanGoalEntry(goalId);
  var crafts = entry ? (entry.crafts || []) : (plan.crafts || []);
  var exchanges = entry ? (entry.exchanges || []) : (plan.exchanges || []);
  var ready = entry ? (entry.ready === true || entry.status === 'ready') : !!plan.ready;
  var blocked = entry ? (entry.blocked || []) : (plan.blocked || []);
  var craftItems = crafts.map(function(craft) {
    return {
      name: cultivationCraftName(craft),
      count: cultivationCraftAmount(craft),
      station: cultivationCraftStation(craft),
      batches: cultivationCraftBatches(craft),
      inputs: cultivationCraftInputs(craft),
    };
  }).filter(function(item) { return item.count > 0; });
  var exchangeItems = (Array.isArray(exchanges) ? exchanges : []).map(function(ex) {
    ex = ex || {};
    var count = Number(ex.quantity != null ? ex.quantity : ex.count) || 0;
    var cost = Number(ex.cost != null ? ex.cost : (ex.currency_cost != null ? ex.currency_cost : ex.total_cost)) || 0;
    var curName = cultivationItemName(ex.currency_id);
    return {
      name: ex.name || cultivationItemName(ex.item_id),
      count: count,
      station: '采购中心红票商店',
      batches: 1,
      inputs: cost > 0 ? [curName + ' ×' + cost] : [],
    };
  }).filter(function(item) { return item.count > 0; });
  return {
    ready: ready,
    items: exchangeItems.concat(craftItems),
    blocked: blocked.map(function(item) {
      item = item || {};
      return {
        item_id: String(item.item_id || ''),
        reason: String(item.reason || ''),
        count: Number(item.count) || 0,
        name: item.name || cultivationItemName(item.item_id),
        detail: String(item.detail || ''),
      };
    }),
  };
}

function cultivationAggregate() {
  var plan = cultivationData().plan || {};
  var missing = plan.missing || {};
  var crafts = plan.crafts || [];
  var exchanges = Array.isArray(plan.exchanges) ? plan.exchanges : [];
  var exchangeEntries = exchanges.map(function(ex) {
    ex = ex || {};
    var count = Number(ex.quantity != null ? ex.quantity : ex.count) || 0;
    var cost = Number(ex.cost != null ? ex.cost : (ex.currency_cost != null ? ex.currency_cost : ex.total_cost)) || 0;
    var curName = cultivationItemName(ex.currency_id);
    return {
      name: (ex.name || cultivationItemName(ex.item_id)) +
        (cost > 0 ? '（红票兑换：' + curName + ' ×' + cost + '）' : ''),
      count: count,
    };
  }).filter(function(item) { return item.count > 0; });
  var craftEntries = crafts.map(function(craft) {
    return {
      name: cultivationCraftName(craft),
      count: cultivationCraftAmount(craft),
    };
  }).filter(function(item) { return item.count > 0; });
  return {
    missing: Object.keys(missing).map(function(itemId) {
      return {name: cultivationItemName(itemId), count: Number(missing[itemId]) || 0};
    }).filter(function(entry) { return entry.count > 0; }),
    crafts: exchangeEntries.concat(craftEntries),
    blocked: (plan.blocked || []).map(function(item) {
      item = item || {};
      return {
        item_id: String(item.item_id || ''),
        reason: String(item.reason || ''),
        count: Number(item.count) || 0,
        name: item.name || cultivationItemName(item.item_id),
        detail: String(item.detail || ''),
      };
    }),
    ready: !!plan.ready,
  };
}

function cultivationEffectiveAutoElite() {
  var state = cultivationState();
  var settings = state.settingsDraft || cultivationSettings();
  return !!settings.auto_elite;
}

function cultivationGoalStatus(goal) {
  if (goal.completed) return '已完成';
  if (goal.enabled === false) return '已暂停';
  if (!cultivationInventoryVerified()) return '库存待确认';
  var planEntry = cultivationPlanGoalEntry(goal.id);
  if (!planEntry) return '待计算';
  var autoElite = cultivationEffectiveAutoElite();
  var curElite = Number(goal.current_elite) || 0;
  var tgtElite = Number(goal.target_elite) || 0;
  var promo = planEntry.promotion || null;
  var verifiedReady = promo ? (Number(promo.verified_ready_elite) || 0) : 0;
  if (planEntry.status === 'blocked') {
    var manual = (planEntry.blocked || []).some(function(item) {
      return item && item.reason === 'manual_exchange';
    });
    return manual ? '人工兑换阻塞' : '无法自动获取';
  }
  if (planEntry.status === 'missing') {
    if (verifiedReady > curElite && verifiedReady < tgtElite) {
      return '精英' + verifiedReady + '材料已齐 · 精英' + tgtElite + '材料不足';
    }
    if (curElite < tgtElite) {
      return '材料不足（阻塞于精英' + (curElite + 1) + '）';
    }
    return '材料不足';
  }
  if (planEntry.status === 'ready') {
    if (autoElite && tgtElite > curElite) {
      return Number(goal.target_level) > 1
        ? '精英材料齐备，待自动晋升（收尾等级需手动）'
        : '原料齐备，待自动精英化';
    }
    if (autoElite && tgtElite === curElite) {
      return '精英已达成 · 经验/龙门币齐备，待手动升级';
    }
    return '原料齐备，待手动合成/培养';
  }
  return '状态待确认';
}

// currency_unknown is an unconfirmed balance, not a missing material, so it
// must never read as "缺 0 份" or expose the raw item id.
function cultivationBlockedHtml(entries, prefix) {
  if (!entries || !entries.length) return '';
  var currencyParts = [];
  var manualParts = [];
  var otherParts = [];
  entries.forEach(function(entry) {
    entry = entry || {};
    var detail = entry.detail ? '（' + esc(entry.detail) + '）' : '';
    if (entry.reason === 'currency_unknown') {
      currencyParts.push('龙门币余额未知（请先识别仓库确认龙门币余额）');
      return;
    }
    if (entry.reason === 'manual_exchange') {
      manualParts.push(esc(entry.name || cultivationItemName(entry.item_id)) + detail);
      return;
    }
    otherParts.push(esc(entry.name || cultivationItemName(entry.item_id)) + detail);
  });
  var parts = [];
  if (currencyParts.length) parts.push(currencyParts.join('、'));
  if (manualParts.length) parts.push('需手动兑换：' + manualParts.join('、'));
  if (otherParts.length) parts.push(prefix + otherParts.join('、'));
  return parts.length ? '<div class="cult-error">' + parts.join('；') + '</div>' : '';
}

function cultivationErrorText(data) {
  if (!data) return '';
  if (data.error && typeof data.error === 'string') return data.error;
  if (data.error && data.error.message) return String(data.error.message);
  return '';
}

function cultivationErrorCode(data) {
  return (data && data.error && data.error.code) ? String(data.error.code) : '';
}

function cultivationStageOptions(current) {
  var stages = (cultivationCatalog().stages || []).map(function(entry) {
    return typeof entry === 'string' ? entry : String(entry.stage || '');
  }).filter(function(stage) { return !!stage; });
  var value = String(current || '');
  if (value && stages.indexOf(value) < 0) stages.unshift(value);
  if (!stages.length) stages.push('1-7');
  return stages.map(function(stage) {
    return '<option value="' + esc(stage) + '"' + (stage === value ? ' selected' : '') + '>' +
      esc(stage) + '</option>';
  }).join('');
}

function cultivationCatalogVersion(catalog) {
  if (!catalog || typeof catalog !== 'object') return '';
  var source = catalog.source && typeof catalog.source === 'object' ? catalog.source : {};
  var commit = String(source.commit || '');
  var generatedAt = String(catalog.generated_at || '');
  var operators = catalog.operators && typeof catalog.operators === 'object' ? catalog.operators : {};
  return commit + ':' + generatedAt + ':' + Object.keys(operators).length;
}

function applyCultivationPayload(payload, options) {
  var state = cultivationState();
  var preserveDraft = !!(options && options.preserveDraft);
  var keepMessages = !!(options && options.keepMessages);
  var nextData = payload || {};
  if (nextData.catalog && typeof nextData.catalog === 'object') {
    state.catalog = nextData.catalog;
    state.catalogVersion = typeof nextData.catalog_version === 'string' && nextData.catalog_version
      ? nextData.catalog_version
      : cultivationCatalogVersion(nextData.catalog);
  } else if (nextData.catalog_omitted && state.catalog) {
    nextData = Object.assign({}, nextData, {catalog: state.catalog});
    if (typeof nextData.catalog_version === 'string' && nextData.catalog_version) {
      state.catalogVersion = nextData.catalog_version;
    }
  }
  state.data = nextData;
  state.loaded = true;
  state.loading = false;
  if (!preserveDraft) state.draft = null;
  if (!state.settingsDirty || !preserveDraft) {
    state.settingsDraft = cultivationSettings();
    state.settingsDirty = false;
    state.thresholdRaw = undefined;
  }
  if (!state.balanceDirty || !preserveDraft) {
    var currency = cultivationCurrency();
    state.balanceDraft = currency.available ? String(currency.balance) : '';
    state.balanceDirty = false;
  }
  if (!keepMessages) state.error = '';
  return state;
}

// Single GET path with a sequence guard: a newer write invalidates any
// in-flight read so a stale payload can never overwrite fresher state.
async function cultivationFetch(options) {
  var state = cultivationState();
  state.fetchSeq += 1;
  var seq = state.fetchSeq;
  var path = 'cultivation';
  if (options && options.poll && state.catalog && state.catalogVersion) {
    path += '?catalog_version=' + encodeURIComponent(state.catalogVersion);
  }
  var response = await apiResponse(path);
  if (seq !== cultivationState().fetchSeq) return {stale: true};
  if (!response.ok || !response.data) {
    return {error: cultivationErrorText(response.data) || '读取培养数据失败'};
  }
  var data = response.data;
  if (data.catalog_omitted && !data.catalog) {
    if (state.catalog) {
      data = Object.assign({}, data, {catalog: state.catalog});
    } else {
      var fullResponse = await apiResponse('cultivation');
      if (seq !== cultivationState().fetchSeq) return {stale: true};
      if (!fullResponse.ok || !fullResponse.data) {
        return {error: cultivationErrorText(fullResponse.data) || '读取培养数据失败'};
      }
      data = fullResponse.data;
    }
  }
  if (data.catalog && typeof data.catalog === 'object') {
    state.catalog = data.catalog;
    state.catalogVersion = typeof data.catalog_version === 'string' && data.catalog_version
      ? data.catalog_version
      : cultivationCatalogVersion(data.catalog);
  } else if (typeof data.catalog_version === 'string' && data.catalog_version) {
    state.catalogVersion = data.catalog_version;
  }
  return {data: data};
}

async function loadCultivation(options) {
  var state = cultivationState();
  var preserveDraft = !(options && options.clearDraft);
  if (state.loading) return state.data;
  state.loading = true;
  try {
    var result = await cultivationFetch();
    if (result.error) {
      state.error = result.error;
      return state.data;
    }
    if (!result.data) return state.data;
    applyCultivationPayload(result.data, {preserveDraft: preserveDraft});
    state.pollFingerprint = cultivationFingerprint(result.data);
    return state.data;
  } finally {
    state.loading = false;
    cultivationRenderIfVisible();
  }
}

function cultivationRenderIfVisible() {
  if (S.page !== 'cultivation') return;
  var hasScroll = typeof window !== 'undefined' && typeof window.scrollY === 'number';
  var prevScrollY = hasScroll ? window.scrollY : null;
  var prevPickerScroll = null;
  var prevMasteryScroll = null;
  if (typeof document !== 'undefined' && typeof document.querySelector === 'function') {
    var opPicker = document.querySelector('#cultOperatorPickerMount .cult-picker');
    if (opPicker && typeof opPicker.scrollTop === 'number') prevPickerScroll = opPicker.scrollTop;
    var mPicker = document.getElementById('cultMasteryAvatarGrid');
    if (mPicker && typeof mPicker.scrollTop === 'number') prevMasteryScroll = mPicker.scrollTop;
  }
  render();
  if (typeof document !== 'undefined' && typeof document.querySelector === 'function') {
    if (prevPickerScroll !== null) {
      var nextOpPicker = document.querySelector('#cultOperatorPickerMount .cult-picker');
      if (nextOpPicker) nextOpPicker.scrollTop = prevPickerScroll;
    }
    if (prevMasteryScroll !== null) {
      var nextMPicker = document.getElementById('cultMasteryAvatarGrid');
      if (nextMPicker) nextMPicker.scrollTop = prevMasteryScroll;
    }
  }
  if (prevScrollY !== null && typeof window.scrollTo === 'function') {
    try { window.scrollTo(0, prevScrollY); } catch (_) {}
  }
}

// Every write re-reads the persisted payload with a real GET. The POST response
// is only used to learn the new goal id, never as proof of what was stored.
async function cultivationReadBack() {
  var result = await cultivationFetch();
  return result.data || null;
}

function cultivationGoalSaved(goals, draft, savedId) {
  if (!Array.isArray(goals) || !draft) return false;
  var expected = {
    operator_id: draft.operator_id,
    current_elite: Number(draft.current_elite),
    current_level: Number(draft.current_level),
    target_elite: Number(draft.target_elite),
    target_level: Number(draft.target_level),
  };
  return goals.some(function(goal) {
    if (!goal) return false;
    if (savedId && goal.id !== savedId) return false;
    if (!savedId && goal.operator_id !== expected.operator_id) return false;
    return Number(goal.current_elite) === expected.current_elite &&
      Number(goal.current_level) === expected.current_level &&
      Number(goal.target_elite) === expected.target_elite &&
      Number(goal.target_level) === expected.target_level;
  });
}

// ─── Background refresh (page has to show the runner's inventory/runtime) ───
var cultivationPollTimer = null;
var CULTIVATION_POLL_MS = 5000;

function cultivationFingerprint(data) {
  if (!data) return '';
  var cat = data.catalog || {};
  return cultivationFingerprintValue({
    revision: data.revision,
    settings: data.settings,
    goals: data.goals,
    mastery: cultivationFingerprintMastery(data.mastery),
    inventory: data.inventory,
    currency: data.currency,
    red_ticket: data.red_ticket,
    runtime: data.runtime,
    plan: data.plan,
    catalog_meta: {
      commit: String(((cat.source || {}).commit) || ''),
      generated_at: String(cat.generated_at || ''),
      count: Object.keys(cat.operators || {}).length,
    },
    snapshot_status: cultivationFingerprintSnapshotStatus(data.snapshot_status),
    operator_snapshot: data.operator_snapshot,
    weekly_context: data.weekly_context,
    activity_agent: cultivationFingerprintActivityAgent(data.activity_agent),
    notifications: data.notifications,
  });
}

var CULTIVATION_VOLATILE_TIMING_KEYS = {
  remaining_seconds: true,
  finish_in_seconds: true,
  wake_in_seconds: true,
  countdown_seconds: true,
  server_now: true,
  now: true,
};

function cultivationFingerprintMastery(mastery) {
  if (!mastery || typeof mastery !== 'object') return mastery;
  var copy = {};
  Object.keys(mastery).forEach(function(key) {
    if (key === 'fast_schedule' && mastery.fast_schedule && typeof mastery.fast_schedule === 'object') {
      var fs = {};
      Object.keys(mastery.fast_schedule).forEach(function(fsKey) {
        if (CULTIVATION_VOLATILE_TIMING_KEYS[fsKey]) return;
        fs[fsKey] = mastery.fast_schedule[fsKey];
      });
      copy.fast_schedule = fs;
      return;
    }
    copy[key] = mastery[key];
  });
  return copy;
}

function cultivationFingerprintActivityAgent(agent) {
  if (!agent || typeof agent !== 'object') return agent;
  var copy = {};
  Object.keys(agent).forEach(function(key) {
    if (key === 'active_event' && agent.active_event && typeof agent.active_event === 'object') {
      var ev = {};
      Object.keys(agent.active_event).forEach(function(evKey) {
        if (evKey === 'remaining_seconds') return;
        ev[evKey] = agent.active_event[evKey];
      });
      copy.active_event = ev;
      return;
    }
    copy[key] = agent[key];
  });
  return copy;
}

function cultivationFingerprintSnapshotStatus(status) {
  var value = status || {};
  var result = {};
  Object.keys(value).sort().forEach(function(key) {
    if (key !== 'inventory' && key !== 'operators') {
      result[key] = value[key];
      return;
    }
    var scan = value[key] || {};
    result[key] = {
      available: !!scan.available,
      scanned_at: String(scan.scanned_at || ''),
      stale: scan.stale,
      last_error: String(scan.last_error || ''),
    };
  });
  return result;
}

function cultivationFingerprintValue(value) {
  if (value === undefined) return 'undefined';
  if (value === null || typeof value !== 'object') return JSON.stringify(value);
  if (Array.isArray(value)) {
    return '[' + value.map(cultivationFingerprintValue).join(',') + ']';
  }
  return '{' + Object.keys(value).sort().map(function(key) {
    return JSON.stringify(key) + ':' + cultivationFingerprintValue(value[key]);
  }).join(',') + '}';
}

function cultivationCanRepaint() {
  var state = cultivationState();
  if (typeof document !== 'undefined' && document.activeElement &&
      typeof document.activeElement.tagName === 'string') {
    var activeTag = document.activeElement.tagName.toUpperCase();
    if (activeTag === 'SELECT' || activeTag === 'INPUT' || activeTag === 'TEXTAREA') {
      var main = typeof document.getElementById === 'function' ? document.getElementById('main') : null;
      if (!main || typeof main.contains !== 'function' || main.contains(document.activeElement)) {
        return false;
      }
    }
  }
  return !state.draft && !state.settingsDirty && !state.operatorOpen &&
    !state.balanceDirty && !state.saving && !state.settingsSaving &&
    !state.balanceSaving && !state.goalBusyId && !state.runPending &&
    !state.masteryDraft && !state.masteryQuery && !state.masterySaving && !state.masteryBusyId &&
    !state.actAgentDirty && !state.actAgentSaving;
}

async function confirmCultivationBalance() {
  var state = cultivationState();
  if (state.balanceSaving) return false;
  var parsed = cultivationBalanceValue();
  state.error = '';
  if (!parsed.ok) {
    state.error = parsed.error;
    cultivationRenderIfVisible();
    return false;
  }
  state.balanceSaving = true;
  state.fetchSeq += 1; // invalidate any in-flight read before writing
  cultivationRenderIfVisible();
  try {
    var response = await apiResponse('cultivation/balance', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({balance: parsed.value, revision: (state.data || {}).revision}),
    });
    if (!response.ok) {
      state.error = cultivationErrorText(response.data) || '余额确认失败';
      return false;
    }
    var readData = await cultivationReadBack();
    if (!readData) {
      state.error = '余额读取失败，请刷新后重试';
      return false;
    }
    var currency = readData.currency || {};
    if (!currency.available || Number(currency.balance) !== parsed.value) {
      state.error = '余额读回与提交不一致，请刷新后重试';
      return false;
    }
    state.balanceDirty = false;
    applyCultivationPayload(readData, {preserveDraft: true, keepMessages: true});
    state.notice = '龙门币余额已确认';
    return true;
  } finally {
    state.balanceSaving = false;
    cultivationRenderIfVisible();
  }
}

async function refreshCultivation() {
  var state = cultivationState();
  if (state.loading) return false;
  state.loading = true;
  cultivationRenderIfVisible();
  try {
    var result = await cultivationFetch();
    if (result.error) {
      state.error = result.error;
      return false;
    }
    if (!result.data) return false;
    applyCultivationPayload(result.data, {preserveDraft: true, keepMessages: true});
    state.pollFingerprint = cultivationFingerprint(result.data);
    return true;
  } finally {
    state.loading = false;
    cultivationRenderIfVisible();
  }
}

async function cultivationPoll() {
  var state = cultivationState();
  if (S.page !== 'cultivation') return false;
  if (typeof document !== 'undefined' && document.hidden) return false;
  if (state.loading || state.saving || state.settingsSaving || state.goalBusyId || state.runPending) {
    return false;
  }
  var result = await cultivationFetch({poll: true});
  if (!result.data) return false;
  var fingerprint = cultivationFingerprint(result.data);
  var changed = fingerprint !== state.pollFingerprint;
  state.pollFingerprint = fingerprint;
  // Keep the DOM (and the user's input focus) while a draft or settings edit
  // is open; the state still refreshes so a later repaint shows fresh data.
  var holdDom = !cultivationCanRepaint();
  applyCultivationPayload(result.data, {preserveDraft: true, keepMessages: true});
  if (changed && !holdDom) cultivationRenderIfVisible();
  return changed;
}

var cultivationCountdownTimer = null;

function cultivationTickFastCountdowns(nowMs) {
  if (typeof document === 'undefined' || typeof document.querySelectorAll !== 'function') return 0;
  var nodes = document.querySelectorAll('[data-fast-countdown][data-target-iso]');
  if (!nodes || !nodes.length) return 0;
  var updated = 0;
  for (var i = 0; i < nodes.length; i += 1) {
    var el = nodes[i];
    if (!el) continue;
    var iso = typeof el.getAttribute === 'function' ? el.getAttribute('data-target-iso') : '';
    var mode = typeof el.getAttribute === 'function' ? el.getAttribute('data-fast-countdown') : 'finish';
    if (!iso) continue;
    var text = cultivationFormatCountdown(iso, mode, nowMs);
    if (el.textContent !== text) {
      el.textContent = text;
      updated += 1;
    }
  }
  return updated;
}

function cultivationStartCountdownTicker() {
  cultivationStopCountdownTicker();
  if (typeof setInterval !== 'function') return;
  cultivationCountdownTimer = setInterval(function() {
    if (typeof document !== 'undefined' && document.hidden) return;
    if (S.page !== 'cultivation' && S.page !== 'home') return;
    cultivationTickFastCountdowns();
  }, 1000);
}

function cultivationStopCountdownTicker() {
  if (cultivationCountdownTimer === null) return;
  if (typeof clearInterval === 'function') clearInterval(cultivationCountdownTimer);
  cultivationCountdownTimer = null;
}

function cultivationStartPolling() {
  cultivationStopPolling();
  cultivationStartCountdownTicker();
  if (typeof setInterval !== 'function') return;
  cultivationPollTimer = setInterval(cultivationPoll, CULTIVATION_POLL_MS);
}

function cultivationStopPolling() {
  if (cultivationPollTimer !== null) {
    if (typeof clearInterval === 'function') clearInterval(cultivationPollTimer);
    cultivationPollTimer = null;
  }
  if (S.page !== 'home') cultivationStopCountdownTicker();
}

async function saveCultivationGoal() {
  var state = cultivationState();
  if (state.saving) return false;
  if (!state.draft) return false;
  var draft = state.draft;
  state.error = '';
  var errors = cultivationValidateDraft(draft);
  if (errors.length) {
    state.error = errors.join('；');
    cultivationRenderIfVisible();
    return false;
  }
  state.saving = true;
  state.fetchSeq += 1; // invalidate any in-flight read before writing
  cultivationRenderIfVisible();
  try {
    var body = {
      operator_id: draft.operator_id,
      current_elite: Number(draft.current_elite),
      current_level: Number(draft.current_level),
      target_elite: Number(draft.target_elite),
      target_level: Number(draft.target_level),
      revision: (state.data || {}).revision,
    };
    if (draft.id) body.id = draft.id;
    if (draft.completed) {
      // Editing an auto-completed goal with a higher target resumes it.
      // The service still guards current >= target and will answer with a
      // ValueError if the submitted target is not actually higher.
      body.completed = false;
      body.enabled = true;
    }
    var response = await apiResponse('cultivation/goal', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body),
    });
    if (!response.ok) {
      state.error = cultivationErrorText(response.data) || '保存失败';
      return false;
    }
    var savedId = (response.data && response.data.goal && response.data.goal.id) || draft.id || '';
    var readData = await cultivationReadBack();
    if (!readData) {
      state.error = '保存结果读取失败，草稿已保留';
      return false;
    }
    if (!cultivationGoalSaved(readData.goals, draft, savedId)) {
      state.error = '保存后读回与提交内容不一致，草稿已保留';
      return false;
    }
    // Only the goal draft is consumed here: unsaved settings/balance edits
    // must survive a goal save and never be written implicitly.
    applyCultivationPayload(readData, {preserveDraft: true});
    state.draft = null;
    state.notice = '目标已保存，可继续添加下一位';
    return true;
  } finally {
    state.saving = false;
    cultivationRenderIfVisible();
  }
}

async function setCultivationGoalState(goalId, patch) {
  var state = cultivationState();
  if (state.goalBusyId) return false;
  state.goalBusyId = goalId;
  state.error = '';
  state.fetchSeq += 1;
  cultivationRenderIfVisible();
  try {
    var body = Object.assign({id: goalId, revision: (state.data || {}).revision}, patch || {});
    var response = await apiResponse('cultivation/goal-state', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body),
    });
    if (!response.ok) {
      state.error = cultivationErrorText(response.data) || '目标状态更新失败';
      return false;
    }
    var readData = await cultivationReadBack();
    if (!readData) {
      state.error = '目标状态读取失败，请刷新页面确认';
      return false;
    }
    var savedGoal = null;
    (readData.goals || []).forEach(function(goal) {
      if (goal && goal.id === goalId) savedGoal = goal;
    });
    var mismatch = !savedGoal;
    if (savedGoal && patch) {
      Object.keys(patch).forEach(function(key) {
        if (key === 'move') return;
        if (savedGoal[key] !== patch[key]) mismatch = true;
      });
    }
    if (mismatch) {
      state.error = '目标状态读回不一致，请刷新页面后重试';
      return false;
    }
    applyCultivationPayload(readData, {preserveDraft: true});
    state.notice = patch && patch.move ? '目标优先级顺序已更新'
      : (patch && patch.completed ? '目标已标记完成'
      : (patch && patch.enabled === false ? '目标已暂停' : '目标已恢复'));
    return true;
  } finally {
    state.goalBusyId = '';
    cultivationRenderIfVisible();
  }
}

async function saveCultivationSettings() {
  var state = cultivationState();
  if (state.settingsSaving) return false;
  var threshInput = (typeof document !== 'undefined' && typeof document.getElementById === 'function')
    ? document.getElementById('cultThreshold')
    : null;
  var rawThreshCandidate = state.thresholdRaw !== undefined
    ? String(state.thresholdRaw).trim()
    : (threshInput && threshInput.value !== undefined ? String(threshInput.value).trim() : null);
  if (rawThreshCandidate !== null) {
    if (!/^[0-9]+$/.test(rawThreshCandidate)) {
      state.error = '活动保底上限必须是 0 至 9999 的整数';
      cultivationRenderIfVisible();
      return false;
    }
    var numThresh = parseInt(rawThreshCandidate, 10);
    if (!Number.isInteger(numThresh) || numThresh < 0 || numThresh > 9999) {
      state.error = '活动保底上限必须是 0 至 9999 的整数';
      cultivationRenderIfVisible();
      return false;
    }
  }
  var draft = cultivationNormalizeSettingsDraft(state.settingsDraft || cultivationSettings());
  state.settingsDraft = draft;
  var current = cultivationSettings();
  // Only send what changed, while guaranteeing mutually-exclusive settings are NEVER emitted.
  var payload = {revision: (state.data || {}).revision};
  if (!!draft.enabled !== !!current.enabled) payload.enabled = !!draft.enabled;
  if (!!draft.auto_elite !== !!current.auto_elite) payload.auto_elite = !!draft.auto_elite;
  if (draft.priority_mode !== current.priority_mode) payload.priority_mode = draft.priority_mode;
  if (draft.medicine_mode !== current.medicine_mode) payload.medicine_mode = draft.medicine_mode;
  if (draft.fallback_mode !== current.fallback_mode) payload.fallback_mode = draft.fallback_mode;
  if (draft.priority_mode !== 'activity_first' &&
      String(draft.fallback_stage || '') !== String(current.fallback_stage || '')) {
    payload.fallback_stage = String(draft.fallback_stage || '');
  }
  if (Number(draft.activity_threshold) !== Number(current.activity_threshold)) {
    payload.activity_threshold = Number(draft.activity_threshold);
  }
  if (draft.priority_mode === 'activity_first') {
    if ('priority_mode' in payload || 'fallback_mode' in payload) {
      payload.fallback_mode = 'weekly';
    }
    delete payload.fallback_stage;
  }
  if (Object.keys(payload).length <= 1) {
    payload.enabled = !!draft.enabled;
  }
  state.settingsSaving = true;
  state.error = '';
  state.fetchSeq += 1;
  cultivationRenderIfVisible();
  try {
    var response = await apiResponse('cultivation/settings', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload),
    });
    if (!response.ok) {
      state.error = cultivationErrorText(response.data) || '设置保存失败';
      return false;
    }
    var readData = await cultivationReadBack();
    if (!readData) {
      state.error = '设置读取失败，草稿已保留';
      return false;
    }
    var saved = readData.settings || {};
    var savedWctx = readData.weekly_context || {};
    var mismatch = false;
    if ('enabled' in payload && !!saved.enabled !== !!payload.enabled) mismatch = true;
    if ('auto_elite' in payload && !!saved.auto_elite !== !!payload.auto_elite) mismatch = true;
    if ('priority_mode' in payload && saved.priority_mode !== undefined &&
        String(saved.priority_mode) !== String(payload.priority_mode)) mismatch = true;
    if ('medicine_mode' in payload && saved.medicine_mode !== undefined &&
        String(saved.medicine_mode) !== String(payload.medicine_mode)) mismatch = true;
    if ('fallback_mode' in payload && saved.fallback_mode !== undefined &&
        String(saved.fallback_mode) !== String(payload.fallback_mode)) mismatch = true;
    if ('fallback_stage' in payload &&
        String(saved.fallback_stage || '') !== String(payload.fallback_stage)) mismatch = true;
    if ('activity_threshold' in payload && savedWctx.activity_threshold !== undefined &&
        Number(savedWctx.activity_threshold) !== Number(payload.activity_threshold)) mismatch = true;
    if (mismatch) {
      state.error = '设置保存后读回不一致，草稿已保留';
      return false;
    }
    if (S.medicine && S.medicine.data) {
      var syncedMedEnabled = draft.medicine_mode !== 'strict_none';
      S.medicine.data.enabled = syncedMedEnabled;
      S.medicine.data.threshold = Number(draft.activity_threshold);
      S.medicine.data.cultivation_coordination = {
        active: !!saved.enabled,
        enabled: !!saved.enabled,
        revision: Number.isInteger(readData.revision) ? readData.revision : null,
        medicine_mode: saved.enabled ? String(saved.medicine_mode || draft.medicine_mode) : 'inactive',
        priority_mode: saved.enabled ? String(saved.priority_mode || draft.priority_mode) : 'inactive',
        fallback_mode: saved.enabled ? String(saved.fallback_mode || draft.fallback_mode) : 'inactive',
      };
      if (S.medicine.draft && !S.medicine.draftDirty) {
        S.medicine.draft.enabled = syncedMedEnabled;
        S.medicine.draft.threshold = Number(draft.activity_threshold);
      }
      if (S.medicine.loaded && typeof api === 'function' && typeof applyMedicinePayload === 'function') {
        try {
          var freshMed = await api('medicine-plan');
          if (freshMed && freshMed.ok !== false && Array.isArray(freshMed.rules)) {
            applyMedicinePayload(freshMed, {preserveDraft: true});
          }
        } catch (_) {}
      }
    }
    state.settingsDirty = false;
    state.thresholdRaw = undefined;
    applyCultivationPayload(readData, {preserveDraft: true});
    state.notice = '设置已保存';
    return true;
  } finally {
    state.settingsSaving = false;
    cultivationRenderIfVisible();
  }
}

async function startCultivationRun(mode) {
  var state = cultivationState();
  if (state.runPending) return false;
  if (mode !== 'scan' && mode !== 'run') return false;
  state.runPending = true;
  state.error = '';
  state.fetchSeq += 1;
  cultivationRenderIfVisible();
  try {
    var response = await apiResponse('cultivation/' + mode, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: '{}',
    });
    if (!response.ok || !response.data || response.data.ok === false) {
      state.error = cultivationErrorText(response.data) || '任务未能启动';
      return false;
    }
    state.notice = mode === 'scan' ? '库存识别已开始' : '培养刷取已开始';
    await loadCultivation({preserveDraft: true});
    return true;
  } finally {
    state.runPending = false;
    cultivationRenderIfVisible();
  }
}

async function startCultivationEliteRun() {
  var state = cultivationState();
  if (state.runPending) return false;
  state.runPending = true;
  state.error = '';
  state.fetchSeq += 1;
  cultivationRenderIfVisible();
  try {
    var response = await apiResponse('cultivation/elite-run', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: '{}',
    });
    if (!response.ok || !response.data || response.data.ok === false) {
      state.error = cultivationErrorText(response.data) || '干员精英化未能启动';
      return false;
    }
    state.notice = '干员精英化已开始（含红票兑换助剂、制造站双芯片与加工站合成）';
    await loadCultivation({preserveDraft: true});
    return true;
  } finally {
    state.runPending = false;
    cultivationRenderIfVisible();
  }
}

function renderCultivation() {
  var state = cultivationState();
  if (!state.data) {
    return '<section class="card"><div class="section-title">干员培养目标</div>' +
      '<div class="cult-empty">' + esc(state.error || '正在读取培养数据…') + '</div></section>';
  }
  var settings = cultivationNormalizeSettingsDraft(state.settingsDraft || cultivationSettings());
  var chrome = cultivationSettingsChrome(state);
  var runtime = cultivationRuntime();
  var inventoryVerified = cultivationInventoryVerified();
  var currency = cultivationCurrency();
  var redTicket = cultivationRedTicket();
  var readyEliteCount = cultivationReadyEliteGoals().length;
  var operatorScan = cultivationOperatorScan();
  var inventoryScan = cultivationInventoryScan();
  var aggregate = cultivationAggregate();
  var goals = cultivationData().goals || [];
  var mastery = cultivationMastery();
  var actPayload = activityAgentPayload();
  var actEv = actPayload && actPayload.active_event ? actPayload.active_event : null;
  var actDec = (actPayload && actPayload.decision) || {};
  var activeTab = state.activeTab || 'goals';
  if (activeTab === 'activity' && !actPayload) activeTab = 'goals';

  var activeGoalCount = goals.filter(function(g) { return g && !g.completed && g.enabled !== false; }).length;
  var activeMasteryCount = mastery.plans.filter(function(p) { return p && !p.completed && p.enabled !== false; }).length;
  var catalogInfo = cultivationCatalogSummary();
  var runtimeLabel = CULTIVATION_RUNTIME_LABELS[runtime.status] || (runtime.status || '空闲');
  var runtimeLine = '运行状态：' + runtimeLabel +
    (runtime.message ? ' · ' + runtime.message : '') +
    (runtime.updated_at ? ' · 更新于 ' + cultivationFormatTime(runtime.updated_at) : '');
  var operatorLine = operatorScan.available
    ? '干员扫描时间：' + (cultivationFormatTime(operatorScan.scanned_at) || '未知') + ' · ' + cultivationScanFreshness(operatorScan) +
      (operatorScan.last_error ? '（上次扫描失败）' : '')
    : '干员扫描：未做干员扫描（请手动执行一次）';
  var inventoryLine = inventoryScan.available
    ? '库存识别时间：' + (cultivationFormatTime(inventoryScan.scanned_at) || '未识别') + ' · ' + cultivationScanFreshness(inventoryScan) +
      (inventoryScan.last_error ? '（上次识别失败）' : '')
    : '库存未确认 · 上次识别时间：' + (cultivationFormatTime(inventoryScan.scanned_at) || '无') + '（旧快照，仅供参考）';
  var catalogLine = catalogInfo.count > 0
    ? ('培养目录：' + catalogInfo.count + ' 名干员' + (catalogInfo.shortCommit ? ('（' + catalogInfo.shortCommit + '）') : ''))
    : '';
  var currencyLine = currency.available
    ? '龙门币余额（余额来源：' + cultivationCurrencySourceLabel(currency) + '）：' + currency.balance +
      (currency.confirmed_at ? '（确认于 ' + cultivationFormatTime(currency.confirmed_at) + '）' : '') +
      ' · 源石补货等可能花钱的操作及手动培养后，需重新确认'
    : '龙门币余额未知（余额来源：未知；请先识别仓库确认龙门币余额；手动填写仅作临时校正），暂不按缺口自动刷钱（仍会执行你指定的备用关卡）';
  var redTicketLine = redTicket
    ? (redTicket.available
      ? ('采购凭证（红票）库存：' + redTicket.balance + ' 张（缺芯片助剂时每 90 红票自动换 1 份，红票不足时按 AP-5 自动刷取）')
      : '采购凭证（红票）库存：待识别仓库确认')
    : '';

  var goalCards = goals.map(function(goal, index) {
    return renderCultivationGoal(goal, index, goals.length);
  }).join('');

  var eliteRunTitle = readyEliteCount > 0
    ? '立即对 ' + readyEliteCount + ' 名已复核齐料的干员执行自动晋升'
    : '暂无已复核且齐料的精英化目标';
  var medicinePolicyBanner = settings.medicine_mode === 'cultivation_all'
    ? '当前理智药档位为“速刷培养”：开放缺口刷取可使用自然理智与库存理智药（转入兜底后停吃非临期药），全程不使用源石。'
    : (settings.medicine_mode === 'strict_none'
      ? '当前理智药档位为“严格禁药”：培养与兜底全程只消耗自然理智，不吃理智药、不使用源石。'
      : '当前理智药档位为“仅临期清药”：平时只消耗自然理智，仅在理智药临期场次自动清药，全程不使用源石。');

  var actBadge = actEv
    ? (actDec.selected_stage || actEv.prefix || '进行中')
    : '空闲';

  var warningsHtml = '' +
    (inventoryVerified ? '' :
      '<div class="cult-warn"><b>库存未确认</b>：下面的缺口和齐料判断来自上一次库存快照，不能作为齐料依据。请先点“库存识别”，识别完成后再看缺口与通知。</div>') +
    (!operatorScan.available ?
      '<div class="cult-warn"><b>尚未进行干员扫描</b>：可以先从全图鉴添加目标；开始刷取前会先复核实际练度与库存，不拥有或未确认的目标不会盲刷。</div>' : '') +
    (operatorScan.available && operatorScan.stale === true ?
      '<div class="cult-warn">干员扫描已过期：开始刷取前会重新复核实际练度，已达到目标的目标会自动标记完成。</div>' : '') +
    (currency.available ? '' :
      '<div class="cult-warn"><b>龙门币余额未知</b>：请先识别仓库确认龙门币；手动填写只作临时校正，下一次成功仓库识别会覆盖。确认之前不会按缺口自动刷钱——该限制只针对缺口规划，仍会执行你指定的备用关卡。资源齐料判断与齐料通知需要可信的仓库余额；目标已实际达成的通知不受余额影响。源石补货等可能花钱的操作及手动培养后，请重新识别仓库。</div>');

  return '<section class="cult-console">' +
    '<div class="control-strip cult-master-strip">' +
      '<div class="control-group">' +
        '<label class="cult-switch-inline"><input type="checkbox" id="cultEnabled" ' + (settings.enabled ? 'checked' : '') +
          ' onchange="cultivationSetSettings({enabled:this.checked})"><span>启用培养刷取</span></label>' +
        '<span class="cult-tag" id="cultSettingsDirtyTag"' + chrome.settingsTagAttr + '>' + esc(chrome.settingsTag) + '</span>' +
        '<label class="cult-switch-inline"><input type="checkbox" id="cultAutoElite" ' + (settings.auto_elite ? 'checked' : '') +
          ' onchange="cultivationSetSettings({auto_elite:this.checked})"><span>自动推进精英化</span></label>' +
        '<div class="cult-balance-inline">' +
          '<label for="cultBalance">龙门币</label>' +
          '<input id="cultBalance" type="text" inputmode="numeric" value="' + esc(cultivationBalanceInputValue()) +
            '" placeholder="未知" oninput="cultivationSetBalance(this.value)">' +
          '<button type="button" class="btn btn-sm btn-s" onclick="confirmCultivationBalance()" ' +
            (state.balanceSaving ? 'disabled' : '') + '>确认余额</button>' +
          '<span class="cult-tag" id="cultBalanceDirtyTag"' + chrome.balanceTagAttr + '>' + esc(chrome.balanceTag) + '</span>' +
        '</div>' +
      '</div>' +
      '<div class="control-group">' +
        '<button type="button" class="' + chrome.buttonClass + ' btn-sm" id="cultSettingsSave" onclick="saveCultivationSettings()" ' +
          (state.settingsSaving ? 'disabled' : '') + '>' + esc(chrome.buttonLabel) + '</button>' +
        '<button type="button" class="btn btn-sm btn-s" onclick="refreshCultivation()" ' + (state.loading ? 'disabled' : '') + '>刷新状态</button>' +
        '<button type="button" class="btn btn-sm btn-s" onclick="startCultivationRun(\'scan\')" ' + (state.runPending ? 'disabled' : '') + '>库存识别</button>' +
        '<button type="button" class="btn btn-sm btn-p" onclick="startCultivationRun(\'run\')" ' + (state.runPending ? 'disabled' : '') + '>立即运行</button>' +
        '<button type="button" class="btn btn-sm btn-s" id="cultEliteRunBtn" title="' + esc(eliteRunTitle) + '" onclick="startCultivationEliteRun()" ' +
          ((state.runPending || !readyEliteCount) ? 'disabled' : '') +
          '>立即精英化' + (readyEliteCount > 0 ? '（' + readyEliteCount + '）' : '') + '</button>' +
      '</div>' +
    '</div>' +
    '<div class="cult-note cult-dirty-bar" id="cultSettingsNote"' + chrome.settingsNoteAttr + '>' +
      '开关（含自动推进精英化）或备用关卡改动尚未保存；保存目标不会一并保存设置。</div>' +
    '<div class="cult-telemetry-bar">' +
      '<span>' + esc(runtimeLine) + '</span>' +
      '<span>' + esc(operatorLine) + '</span>' +
      '<span>' + esc(inventoryLine) + '</span>' +
      (catalogLine ? ('<span class="mono">' + esc(catalogLine) + '</span>') : '') +
      (redTicket && redTicket.available ? ('<span class="mono">红票 ' + redTicket.balance + '</span>') : '') +
    '</div>' +
    (state.error ? '<div class="cult-error" style="margin:10px 24px 0">' + esc(state.error) + '</div>' : '') +
    (state.notice ? '<div class="cult-result" style="margin:10px 24px 0">' + esc(state.notice) + '</div>' : '') +
    (warningsHtml ? '<div class="cult-warnings-stack">' + warningsHtml + '</div>' : '') +
    '<details class="cult-policy-details">' +
      '<summary>培养策略、余额来源与理智药规则说明</summary>' +
      '<div class="cult-policy-body">' +
        '<p>' + esc(currencyLine) + (redTicketLine ? ' · ' + esc(redTicketLine) : '') + '</p>' +
        '<p>保存启用后，日常优先刷培养缺口；齐料或本未开放时刷下方备用关卡。关闭后按周计划执行。开始前复核实际练度和库存，按最新缺口刷取；任务结束刷新。</p>' +
        '<p>原料齐全不等同于已经升级。' + esc(medicinePolicyBanner) +
        (settings.auto_elite
          ? '当前已开启“自动推进精英化”：已复核齐料的精英阶段会自动升满前置等级、完成红票换助剂/制造站双芯片/加工站合成并晋升（晋升后停在新阶段 1 级）；仅最终目标阶段高于 1 级的收尾等级（如精2 1级→60级）才需要你手动在游戏内完成。'
          : '当前未开启“自动推进精英化”：刷齐下位原料后不会自动合成或晋升，合成与升级仍需要你手动在游戏内完成（也可勾选上方“自动推进精英化”保存启用）。') +
        ' 备用关卡：目标关卡未开放或目标已齐备时，使用备用关卡。成功仓库识别会覆盖此处的临时校正。“立即精英化”仅推进已齐料的精英阶段并在下一阶段缺料处自动停下。</p></div>' +
    '</details>' +
    '<div class="tabs cult-subtabs" role="tablist">' +
      '<button type="button" role="tab" id="cultTabBtn_goals" class="tab' + (activeTab === 'goals' ? ' is-active' : '') +
        '" aria-selected="' + (activeTab === 'goals' ? 'true' : 'false') + '" onclick="cultivationSetTab(\'goals\')">' +
        '干员培养目标 <span class="tab-count">' + activeGoalCount + '</span></button>' +
      (actPayload ? (
        '<button type="button" role="tab" id="cultTabBtn_activity" class="tab' + (activeTab === 'activity' ? ' is-active' : '') +
          '" aria-selected="' + (activeTab === 'activity' ? 'true' : 'false') + '" onclick="cultivationSetTab(\'activity\')">' +
          '活动代理与搬店 <span class="tab-count">' + esc(actBadge) + '</span></button>'
      ) : '') +
      '<button type="button" role="tab" id="cultTabBtn_mastery" class="tab' + (activeTab === 'mastery' ? ' is-active' : '') +
        '" aria-selected="' + (activeTab === 'mastery' ? 'true' : 'false') + '" onclick="cultivationSetTab(\'mastery\')">' +
        '技能专精升级 <span class="tab-count">' + activeMasteryCount + '</span></button>' +
    '</div>' +
    '<div id="cultTabPanel_goals" class="cult-tab-panel' + (activeTab === 'goals' ? ' is-active' : '') + '">' +
      '<div class="cult-sched-flow cult-sched-summary-strip">' + cultivationScheduleFlowHtml(settings) + '</div>' +
      '<div class="cult-card cult-goals-pane"><div class="cult-section-title">目标列表（按优先级顺序 · 可自由排序）</div>' +
        (goalCards || '<div class="cult-empty">还没有培养目标，先在下方选择干员。</div>') +
      '</div>' +
      '<div class="cult-grid">' +
        '<div class="cult-card">' + renderCultivationDraft() + '</div>' +
        '<div class="cult-card">' + renderCultivationPlan(aggregate) + '</div>' +
      '</div>' +
      '<div id="cultScheduleMount">' + renderCultivationScheduleWaterfall(settings) + '</div>' +
    '</div>' +
    (actPayload ? (
      '<div id="cultTabPanel_activity" class="cult-tab-panel' + (activeTab === 'activity' ? ' is-active' : '') + '">' +
        renderActivityAgentWindow() +
      '</div>'
    ) : '') +
    '<div id="cultTabPanel_mastery" class="cult-tab-panel' + (activeTab === 'mastery' ? ' is-active' : '') + '">' +
      renderCultivationMasteryWindow() +
    '</div>' +
  '</section>';
}

function renderCultivationDraft() {
  var state = cultivationState();
  var scan = cultivationOperatorScan();
  if (!state.draft) {
    return '<div class="cult-section-title">选择干员</div>' +
      cultivationPickerControls(scan) +
      '<div class="cult-note" style="margin-top:12px">默认只列出已拥有的干员；点击卡片会带入当前精英/等级，' +
      '你只需要设置目标练度。全图鉴是显式切换，未拥有干员不可选。</div>' +
      '<div id="cultOperatorPickerMount">' + cultivationPickerList(scan) + '</div>';
  }
  var draft = state.draft;
  var levels = cultivationMaxLevels(draft.operator_id);
  var eliteOptions = levels.map(function(_cap, elite) {
    return '<option value="' + elite + '"' + (Number(draft.current_elite) === elite ? ' selected' : '') + '>' +
      cultivationEliteName(elite) + '</option>';
  }).join('');
  var targetEliteOptions = levels.map(function(_cap, elite) {
    return '<option value="' + elite + '"' + (Number(draft.target_elite) === elite ? ' selected' : '') + '>' +
      cultivationEliteName(elite) + '（上限 ' + cultivationLevelCap(draft.operator_id, elite) + '）</option>';
  }).join('');
  var errors = cultivationValidateDraft(draft);
  var completedNote = draft.completed
    ? '<div class="cult-note">该目标已达成：会先通知并继续用备用关卡；编辑更高目标只影响后续继续培养，' +
      '保存后按新目标接续。</div>'
    : '';
  var snapshotNote = draft.from_snapshot && draft.snapshot_at
    ? '已带入 ' + esc(cultivationFormatTime(draft.snapshot_at)) + ' 的干员扫描结果'
    : '未带入扫描结果，请手动填写当前练度';
  return '<div class="cult-section-title">' + (draft.id ? '编辑目标' : '新增目标') +
      ' · ' + esc(draft.operator_name ||
        cultivationOperatorName(draft.operator_id, cultivationPlanGoalEntry(draft.id))) + '</div>' +
    '<div class="cult-toolbar" style="margin-top:12px">' +
      '<div class="cult-field"><label>当前精英</label>' +
        '<select id="cultCurrentElite" onchange="cultivationDraftField(\'current_elite\', this.value)">' + eliteOptions + '</select></div>' +
      '<div class="cult-field"><label>当前等级</label>' +
        '<input type="text" id="cultCurrentLevel" value="' + esc(draft.current_level) + '" ' +
        'oninput="cultivationDraftField(\'current_level\', this.value)"></div>' +
      '<div class="cult-field"><label>目标精英</label>' +
        '<select id="cultTargetElite" onchange="cultivationDraftField(\'target_elite\', this.value)">' + targetEliteOptions + '</select></div>' +
      '<div class="cult-field"><label>目标等级</label>' +
        '<input type="text" id="cultTargetLevel" value="' + esc(draft.target_level) + '" ' +
        'oninput="cultivationDraftField(\'target_level\', this.value)"></div>' +
    '</div>' +
    '<div class="cult-note" style="margin-top:10px">' + snapshotNote + '</div>' +
    completedNote +
    (errors.length ? '<div class="cult-error">' + esc(errors.join('；')) + '</div>' : '') +
    '<div class="cult-actions">' +
      '<button class="btn" onclick="cultivationApplySnapshot()">带入扫描练度</button>' +
      '<button class="btn btn-p" onclick="saveCultivationGoal()" ' + (state.saving ? 'disabled' : '') + '>保存目标</button>' +
      '<button class="btn" onclick="cultivationCancelDraft()">重新选择干员</button>' +
    '</div>';
}

function renderCultivationGoalDirectMaterials(planEntry) {
  if (!planEntry || !planEntry.requirements || typeof planEntry.requirements !== 'object') return '';
  var reqs = planEntry.requirements;
  var missingMap = planEntry.missing || {};
  var craftsList = Array.isArray(planEntry.crafts) ? planEntry.crafts : [];
  var exchangesList = Array.isArray(planEntry.exchanges) ? planEntry.exchanges : [];
  var craftById = {};
  craftsList.forEach(function(c) {
    if (c && c.item_id) craftById[String(c.item_id)] = c;
  });
  var exchangeById = {};
  exchangesList.forEach(function(ex) {
    if (ex && ex.item_id) exchangeById[String(ex.item_id)] = ex;
  });
  function collectMissingInputs(itemId, seen) {
    seen = seen || {};
    if (seen[itemId]) return [];
    seen[itemId] = true;
    var found = [];
    var ex = exchangeById[itemId];
    if (ex && ex.currency_id && Number(missingMap[ex.currency_id]) > 0) {
      found.push(cultivationItemName(ex.currency_id) + ' ×' + Number(missingMap[ex.currency_id]));
    }
    var c = craftById[itemId];
    if (!c || !c.inputs) return found;
    Object.keys(c.inputs).forEach(function(inId) {
      if (Number(missingMap[inId]) > 0) {
        found.push(cultivationItemName(inId) + ' ×' + Number(missingMap[inId]));
      }
      collectMissingInputs(inId, seen).forEach(function(sub) {
        if (found.indexOf(sub) < 0) found.push(sub);
      });
    });
    return found;
  }
  function usesExchange(itemId, seen) {
    seen = seen || {};
    if (seen[itemId]) return false;
    seen[itemId] = true;
    if (exchangeById[itemId]) return true;
    var c = craftById[itemId];
    if (!c || !c.inputs) return false;
    return Object.keys(c.inputs).some(function(inId) {
      return usesExchange(inId, seen);
    });
  }
  var pills = [];
  var order = {lack: 0, craft: 1, ok: 2};
  var items = [];
  Object.keys(reqs).forEach(function(itemId) {
    if (itemId === '4001' || itemId === 'EXP') return;
    var need = Number(reqs[itemId]) || 0;
    if (need <= 0) return;
    var name = cultivationItemName(itemId);
    var directMiss = Number(missingMap[itemId]) || 0;
    var craftEntry = craftById[itemId];
    var exchangeEntry = exchangeById[itemId];
    if (directMiss > 0) {
      items.push({
        kind: 'lack',
        html: '<span class="cult-lack-pill">' + esc(name) + ' ×' + need + '（缺 ' + directMiss + '）</span>',
      });
      return;
    }
    if (exchangeEntry && !craftEntry) {
      var exQty = Number(exchangeEntry.quantity != null ? exchangeEntry.quantity : exchangeEntry.count) || 0;
      var exStock = Math.max(0, need - exQty);
      var exMiss = collectMissingInputs(itemId, {});
      if (exMiss.length > 0) {
        items.push({
          kind: 'lack',
          html: '<span class="cult-lack-pill">' + esc(name) + ' ×' + need +
            '（缺下位：' + esc(exMiss.join('、')) + '）</span>',
        });
      } else {
        items.push({
          kind: 'craft',
          html: '<span class="cult-craft-pill">' + esc(name) + ' ×' + need +
            '（现成 ' + exStock + ' + 红票可换 ' + exQty + ' · 红票兑换后充足）</span>',
        });
      }
      return;
    }
    if (craftEntry) {
      var craftQty = Number(craftEntry.quantity || craftEntry.produced) || 0;
      var haveStock = Math.max(0, need - craftQty);
      var missSubs = collectMissingInputs(itemId, {});
      var hasEx = usesExchange(itemId, {});
      if (missSubs.length > 0) {
        items.push({
          kind: 'lack',
          html: '<span class="cult-lack-pill">' + esc(name) + ' ×' + need +
            '（缺下位：' + esc(missSubs.join('、')) + (hasEx ? '；芯片助剂已由红票覆盖' : '') + '）</span>',
        });
      } else {
        items.push({
          kind: 'craft',
          html: '<span class="cult-craft-pill">' + esc(name) + ' ×' + need +
            '（现成 ' + haveStock + ' + 可合 ' + craftQty + (hasEx ? ' · 含红票换助剂' : '') + ' · 合成后充足）</span>',
        });
      }
      return;
    }
    items.push({
      kind: 'ok',
      html: '<span class="cult-ok-pill">' + esc(name) + ' ×' + need + '（现成充足）</span>',
    });
  });
  if (!items.length) return '';
  items.sort(function(a, b) { return order[a.kind] - order[b.kind]; });
  pills = items.map(function(it) { return it.html; });
  return '<div class="cult-goal-meta">目标材料状态：' + pills.join('') + '</div>';
}

function renderCultivationGoalPhaseBar(goal, promo) {
  if (!goal || goal.completed || !promo || !Array.isArray(promo.phases) || !promo.phases.length) return '';
  if (!cultivationInventoryVerified()) return '';
  var curElite = Number(goal.current_elite) || 0;
  var tgtElite = Number(goal.target_elite) || 0;
  var verifiedReady = Number(promo.verified_ready_elite) || 0;
  var badges = [];
  if (curElite >= 1 && tgtElite >= 2) {
    badges.push('<span class="cult-ok-pill">精英1 已达成</span>');
  }
  promo.phases.forEach(function(ph) {
    if (!ph || !ph.elite) return;
    var el = Number(ph.elite);
    if (ph.ready) {
      var readyNote = verifiedReady >= el ? '已复核齐料，可自动晋升' : '库存齐料（待干员扫描确认）';
      badges.push('<span class="cult-ok-pill">精英' + el + '：' + esc(readyNote) + '</span>');
      return;
    }
    var missMap = ph.missing || {};
    var missParts = Object.keys(missMap).map(function(mid) {
      var cnt = Number(missMap[mid]) || 0;
      return cnt > 0 ? (cultivationItemName(mid) + ' ×' + cnt) : '';
    }).filter(Boolean);
    var exParts = (Array.isArray(ph.exchanges) ? ph.exchanges : []).map(function(ex) {
      var q = Number(ex.quantity != null ? ex.quantity : ex.count) || 0;
      return q > 0 ? ((ex.name || cultivationItemName(ex.item_id)) + ' ×' + q + ' 已由红票覆盖') : '';
    }).filter(Boolean);
    var detail = missParts.length ? ('缺 ' + missParts.join('、')) : '材料/余额待确认';
    if (exParts.length) detail += '；' + exParts.join('、');
    badges.push('<span class="cult-lack-pill">精英' + el + '：' + esc(detail) + '</span>');
  });
  if (!badges.length) return '';
  return '<div class="cult-goal-meta">分阶段进度：' + badges.join(' ') + '</div>';
}

function renderCultivationGoal(goal, index, totalCount) {
  var total = typeof totalCount === 'number' ? totalCount : ((cultivationData().goals || []).length || 1);
  var autoElite = cultivationEffectiveAutoElite();
  var planEntry = cultivationPlanGoalEntry(goal.id);
  var promo = planEntry && planEntry.promotion ? planEntry.promotion : null;
  var verifiedReadyElite = promo ? (Number(promo.verified_ready_elite) || 0) : 0;
  var canAutoPromote = !goal.completed && goal.enabled !== false && verifiedReadyElite > Number(goal.current_elite);
  var goalName = goal.operator_name || cultivationOperatorName(goal.operator_id, planEntry);
  var crafts = cultivationGoalCrafts(goal.id);
  var missing = cultivationGoalMissing(goal.id);
  var classes = 'cult-goal' + (goal.completed ? ' is-completed' : '');
  var statusText = cultivationGoalStatus(goal);
  var statusTagClass = 'cult-tag';
  if (!goal.completed && planEntry) {
    if (planEntry.status === 'missing' || planEntry.status === 'blocked') statusTagClass += ' is-lack';
    else if (planEntry.status === 'ready') statusTagClass += ' is-ready';
  }
  var tags = '<span class="' + statusTagClass + '">' + statusText + '</span>' +
    (crafts.ready && !goal.completed && cultivationInventoryVerified()
      ? '<span class="cult-tag is-ready">' + (crafts.items.length ? '材料已齐 · 合成后充足' : '材料已齐') + '</span>' : '') +
    (canAutoPromote
      ? '<span class="cult-tag is-craft">可自动晋升至' + esc(cultivationEliteName(verifiedReadyElite)) + '</span>' : '');
  var eliteStatusLine = (!goal.completed && goal.elite_status_label)
    ? '<div class="cult-goal-meta">精英化进度：' + esc(goal.elite_status_label) +
      (goal.last_elite_at ? '（' + esc(cultivationFormatTime(goal.last_elite_at)) + '）' : '') + '</div>'
    : '';
  var phaseBarLine = renderCultivationGoalPhaseBar(goal, promo);
  var curEliteNum = Number(goal.current_elite) || 0;
  var tgtEliteNum = Number(goal.target_elite) || 0;
  var readyMissingText = autoElite
    ? (tgtEliteNum > curEliteNum
      ? ('无材料缺口（原料齐备，兑换/合成后充足，待自动精英化' +
         (Number(goal.target_level) > 1 ? '；晋升后收尾等级需手动升级' : '') + '）')
      : '无材料缺口（精英已达成，经验/龙门币齐备，待手动升级）')
    : '无材料缺口（原料齐备，合成后充足，待手动合成/培养）';
  var missingLine = goal.completed
    ? '无需处理'
    : !cultivationInventoryVerified()
      ? '库存待确认'
      : missing.length
        ? missing.map(function(entry) {
            return '<span class="cult-lack-pill">缺 ' + esc(entry.name) + ' ×' + entry.count + '</span>';
          }).join(' ')
        : (planEntry && planEntry.status === 'ready'
          ? '<span class="cult-ok-pill">' + readyMissingText + '</span>'
          : planEntry && planEntry.status === 'blocked'
            ? '<span class="cult-lack-pill">存在人工或其他获取阻塞</span>'
            : '暂未计算缺口');
  var directMaterialsLine = (!goal.completed && cultivationInventoryVerified())
    ? renderCultivationGoalDirectMaterials(planEntry)
    : '';
  var craftLine = goal.completed
    ? '无需处理'
    : (crafts.items.length
      ? crafts.items.map(function(entry) {
          var detail = [];
          if (entry.station) detail.push(entry.station);
          if (entry.batches > 1) detail.push('合成 ' + entry.batches + ' 次');
          if (entry.inputs && entry.inputs.length) detail.push('需 ' + entry.inputs.join(' + '));
          return esc(entry.name) + ' ×' + entry.count +
            (detail.length ? '（' + detail.map(function(value) { return esc(value); }).join('，') + '）' : '');
        }).join('、')
      : '无');
  var craftLabel = autoElite ? '自动兑换/合成清单：' : '手动合成清单：';
  var blockedLine = cultivationBlockedHtml(crafts.blocked, '无法自动获取：');
  var completedNote = goal.completed
    ? '<div class="cult-note">目标已达成，将通知并继续备用关卡；如需继续培养，可编辑更高目标。</div>'
    : '';
  var busy = cultivationState().goalBusyId === goal.id ? ' disabled' : '';
  var topDisabled = (busy || index === 0) ? ' disabled' : '';
  var upDisabled = (busy || index === 0) ? ' disabled' : '';
  var downDisabled = (busy || index >= total - 1) ? ' disabled' : '';
  var actions = '<button type="button" class="btn btn-sm btn-s" title="置顶最高优先级" onclick="setCultivationGoalState(\'' + esc(goal.id) + '\', {move:\'top\'})"' + topDisabled + '>置顶</button>' +
    '<button type="button" class="btn btn-sm btn-s" title="上移一位" onclick="setCultivationGoalState(\'' + esc(goal.id) + '\', {move:\'up\'})"' + upDisabled + '>上移</button>' +
    '<button type="button" class="btn btn-sm btn-s" title="下移一位" onclick="setCultivationGoalState(\'' + esc(goal.id) + '\', {move:\'down\'})"' + downDisabled + '>下移</button>' +
    '<button type="button" class="btn btn-sm btn-s" onclick="cultivationEditGoal(\'' + esc(goal.id) + '\')"' + busy + '>编辑目标</button>';
  if (goal.completed) {
    // No blind resume: the service rejects current >= target, so the goal must
    // be edited to a higher target instead.
    actions += '';
  } else {
    actions += goal.enabled === false
      ? '<button type="button" class="btn btn-sm btn-s" onclick="setCultivationGoalState(\'' + esc(goal.id) + '\', {enabled:true})"' + busy + '>恢复</button>'
      : '<button type="button" class="btn btn-sm btn-s" onclick="setCultivationGoalState(\'' + esc(goal.id) + '\', {enabled:false})"' + busy + '>暂停</button>';
    actions += '<button type="button" class="btn btn-sm btn-s" onclick="setCultivationGoalState(\'' + esc(goal.id) + '\', {completed:true})"' + busy + '>完成</button>';
  }
  return '<div class="' + classes + '">' +
    '<div class="cult-goal-head"><div>' +
      '<div class="cult-goal-name">' + (index + 1) + '. ' + esc(goalName) + tags + '</div>' +
      '<div class="cult-goal-meta">当前 ' + esc(cultivationEliteName(goal.current_elite) + ' ' + goal.current_level + '级') +
        ' → 目标 ' + esc(cultivationEliteName(goal.target_elite) + ' ' + goal.target_level + '级') +
        ' · 优先级 ' + (index + 1) + '（支持置顶/上下调整顺序）</div>' +
      eliteStatusLine +
      phaseBarLine +
      directMaterialsLine +
      '<div class="cult-goal-meta">缺口：' + missingLine + '</div>' +
      '<div class="cult-goal-meta">' + craftLabel + craftLine + '</div>' +
      blockedLine +
      completedNote +
    '</div></div>' +
    '<div class="cult-goal-actions">' + actions + '</div>' +
  '</div>';
}

function renderCultivationPlan(aggregate) {
  var autoElite = cultivationEffectiveAutoElite();
  var readyPillText = autoElite
    ? '无材料缺口，下位原料齐备（兑换/合成后充足），将随日常收尾或点击“立即精英化”自动完成阶段晋升（最终收尾等级需手动升级）。'
    : '无材料缺口，下位原料齐备（合成后充足），等待手动合成并培养。';
  var missing = aggregate.missing.length
    ? '<ul class="cult-list">' + aggregate.missing.map(function(entry) {
        return '<li><span class="cult-lack-pill">缺 ' + esc(entry.name) + ' ×' + entry.count + '</span></li>';
      }).join('') + '</ul>'
    : !cultivationInventoryVerified()
      ? '<div class="cult-note">库存未确认，暂不能判定缺口。</div>'
      : aggregate.ready
        ? '<div class="cult-note"><span class="cult-ok-pill">' + readyPillText + '</span></div>'
        : aggregate.blocked.length
          ? '<div class="cult-note">当前没有可刷取缺口，但存在人工或其他获取阻塞。</div>'
          : '<div class="cult-note">无材料缺口。</div>';
  var crafts = aggregate.crafts.length
    ? '<ul class="cult-list">' + aggregate.crafts.map(function(entry) {
        return '<li><span class="cult-craft-pill">' + esc(entry.name) + ' ×' + entry.count + '</span></li>';
      }).join('') + '</ul>'
    : '<div class="cult-note">' + (autoElite ? '无需额外兑换或合成。' : '暂不需要手动合成。') + '</div>';
  var blocked = cultivationBlockedHtml(aggregate.blocked, '无法自动获取，暂不能自动刷取：');
  var sectionTitle = autoElite ? '缺口与自动兑换/合成清单' : '缺口与手动合成清单';
  var craftSubtitle = autoElite
    ? '材料齐备后由 OperProgress 自动兑换/合成的部分（红票商店 / 制造站 / 加工站）：'
    : '材料齐了之后需要你手动合成的部分：';
  var footerText = !cultivationInventoryVerified()
    ? '库存未确认，暂不能判定原料是否齐备；请先做一次库存识别。'
    : (aggregate.ready
      ? (autoElite
        ? '当前目标原料已齐：可晋升精英阶段将自动执行（也可点击上方“立即精英化”），仅最终收尾等级需手动升级。'
        : '当前目标原料已齐，等待你在游戏内手动合成并培养。')
      : (autoElite
        ? '仍有材料缺口；已齐料的前置精英阶段可先行自动晋升，剩余缺口刷齐后会通过 Telegram 通知你。'
        : '仍有缺口，刷取完成后会通过 Telegram 通知你。'));
  return '<div class="cult-section-title">' + sectionTitle + '</div>' +
    '<div class="cult-note">按当前目标顺序汇总的原料缺口：</div>' + missing +
    '<div class="cult-note" style="margin-top:12px">' + craftSubtitle + '</div>' + crafts +
    blocked +
    '<div class="cult-note" style="margin-top:12px">' + footerText + '</div>';
}

function bindCultivationEvents() {
  // Handlers are inline; re-rendering rebuilds the DOM, so restore the search
  // caret instead of losing focus while typing, without scrolling the page.
  var state = cultivationState();
  // Also self-heals if the page was opened before the navigation hook existed.
  cultivationStartPolling();
  cultivationTickFastCountdowns();
  var targetId = state.activeSearchId || (state.operatorOpen ? 'cultOperatorSearch' : '');
  if (targetId && document && typeof document.getElementById === 'function') {
    var input = document.getElementById(targetId);
    if (input && typeof input.focus === 'function') {
      try {
        input.focus({preventScroll: true});
      } catch (_) {
        input.focus();
      }
      if (typeof input.setSelectionRange === 'function') {
        var end = String(input.value || '').length;
        try { input.setSelectionRange(end, end); } catch (_) {}
      }
    }
  }
  return true;
}

// ─── Skill Mastery Window (OperProgress, independent from Elite/Level goals) ───

var CULTIVATION_MASTERY_RUNTIME_LABELS = {
  idle: '空闲',
  running: '专精执行中',
  succeeded: '已完成',
  failed: '异常',
};

function cultivationMasteryPicker() {
  var state = cultivationState();
  if (!state.masteryPicker) {
    state.masteryPicker = {profession: '', rarity: '', ownedOnly: true};
  }
  return state.masteryPicker;
}

function cultivationSyncMasteryDraftForOperator(draft, operatorId, resetSkillsWhenNew) {
  var pickedId = String(operatorId || '');
  draft.operator_id = pickedId;
  var existingPlan = null;
  cultivationMastery().plans.forEach(function(plan) {
    if (plan && plan.operator_id === pickedId) existingPlan = plan;
  });
  draft.id = existingPlan ? String(existingPlan.id || '') : '';
  if (existingPlan && Array.isArray(existingPlan.skill_mastery) && existingPlan.skill_mastery.length === 3) {
    draft.skill_mastery = existingPlan.skill_mastery.map(function(v) { return Number(v) || 0; });
  } else if (resetSkillsWhenNew || !Array.isArray(draft.skill_mastery) || draft.skill_mastery.length !== 3) {
    draft.skill_mastery = [0, 0, 3];
  }
  draft.current_mastery = existingPlan && Array.isArray(existingPlan.current_mastery) && existingPlan.current_mastery.length === 3
    ? existingPlan.current_mastery.map(function(v) { return Number(v) || 0; })
    : [0, 0, 0];
  draft.auto_skill_level_7 = existingPlan ? existingPlan.auto_skill_level_7 !== false : (draft.auto_skill_level_7 !== false);
  draft.completed = existingPlan ? !!existingPlan.completed : false;
  return draft;
}

function cultivationMasteryPickOperator(operatorId) {
  var state = cultivationState();
  var pickedId = String(operatorId || '');
  if (!pickedId || !cultivationOperatorEntry(pickedId)) return null;
  if (!state.masteryDraft) {
    return cultivationOpenMasteryDraft(pickedId);
  }
  var hadExistingId = !!state.masteryDraft.id;
  cultivationSyncMasteryDraftForOperator(state.masteryDraft, pickedId, hadExistingId);
  state.masteryError = '';
  if (!cultivationSyncMasteryPickerDom()) cultivationRenderIfVisible();
  return state.masteryDraft;
}

function cultivationOpenMasteryDraft(operatorId) {
  var state = cultivationState();
  var candidates = cultivationMasteryOperatorCandidates().filter(function(c) {
    return c.inCatalog !== false;
  });
  var pickedId = String(operatorId || '');
  if (pickedId && !cultivationOperatorEntry(pickedId)) {
    pickedId = '';
  }
  if (!pickedId && candidates.length) {
    var firstUnqueued = candidates.find(function(c) { return !c.masteryPlan || c.masteryPlan.completed; });
    pickedId = (firstUnqueued || candidates[0]).id;
  }
  state.masteryDraft = cultivationSyncMasteryDraftForOperator({
    id: '',
    operator_id: pickedId,
    skill_mastery: [0, 0, 3],
    current_mastery: [0, 0, 0],
    auto_skill_level_7: true,
    completed: false,
  }, pickedId, true);
  state.masteryError = '';
  state.masteryNotice = '';
  cultivationRenderIfVisible();
  return state.masteryDraft;
}

function cultivationEditMasteryPlan(planId) {
  var state = cultivationState();
  var mastery = cultivationMastery();
  var found = null;
  mastery.plans.forEach(function(plan) {
    if (plan && plan.id === planId) found = plan;
  });
  if (!found) return null;
  var targets = Array.isArray(found.skill_mastery) && found.skill_mastery.length === 3
    ? found.skill_mastery.map(function(v) { return Number(v) || 0; })
    : [0, 0, 3];
  var current = Array.isArray(found.current_mastery) && found.current_mastery.length === 3
    ? found.current_mastery.map(function(v) { return Number(v) || 0; })
    : [0, 0, 0];
  state.masteryDraft = {
    id: String(found.id || ''),
    operator_id: String(found.operator_id || ''),
    skill_mastery: targets,
    current_mastery: current,
    auto_skill_level_7: found.auto_skill_level_7 !== false,
    completed: !!found.completed,
  };
  state.masteryError = '';
  state.masteryNotice = '';
  cultivationRenderIfVisible();
  return state.masteryDraft;
}

function cultivationCloseMasteryDraft() {
  var state = cultivationState();
  state.masteryDraft = null;
  state.masteryError = '';
  cultivationRenderIfVisible();
}

function cultivationMasteryDraftField(field, value) {
  var state = cultivationState();
  if (!state.masteryDraft) cultivationOpenMasteryDraft('');
  var draft = state.masteryDraft;
  if (field === 'operator_id') {
    var hadExistingId = !!draft.id;
    cultivationSyncMasteryDraftForOperator(draft, value, hadExistingId);
  } else if (field === 'skill_0' || field === 'skill_1' || field === 'skill_2') {
    var idx = Number(field.split('_')[1]);
    var num = Math.max(0, Math.min(3, parseInt(value, 10) || 0));
    draft.skill_mastery[idx] = num;
  } else if (field === 'auto_skill_level_7') {
    draft.auto_skill_level_7 = !!value;
  }
  state.masteryError = '';
  if (!cultivationSyncMasteryPickerDom()) cultivationRenderIfVisible();
  return draft;
}

function cultivationSyncMasteryPickerDom() {
  if (typeof document === 'undefined' || typeof document.getElementById !== 'function') {
    return false;
  }
  var pickerMount = document.getElementById('cultMasteryPickerMount');
  if (!cultivationIsRealDomNode(pickerMount)) return false;
  var state = cultivationState();
  var candidates = cultivationMasteryOperatorCandidates();
  pickerMount.innerHTML = renderCultivationMasteryAvatarGrid(candidates);
  var draftMount = document.getElementById('cultMasteryDraftMount');
  if (cultivationIsRealDomNode(draftMount)) {
    draftMount.innerHTML = state.masteryDraft
      ? renderCultivationMasteryDraftForm(state.masteryDraft, candidates)
      : '';
  }
  return true;
}

function cultivationSetMasterySearch(query) {
  var state = cultivationState();
  state.masteryQuery = String(query || '');
  state.activeSearchId = state.masteryQuery.trim() ? 'cultMasterySearch' : '';
  var candidates = cultivationMasteryOperatorCandidates().filter(function(c) {
    return c.inCatalog !== false;
  });
  if (state.masteryDraft && candidates.length) {
    var exists = candidates.some(function(item) { return item.id === state.masteryDraft.operator_id; });
    if (!exists) cultivationSyncMasteryDraftForOperator(state.masteryDraft, candidates[0].id, !!state.masteryDraft.id);
  }
  if (!cultivationSyncMasteryPickerDom()) cultivationRenderIfVisible();
}

function cultivationSetMasteryFilters(patch) {
  var picker = cultivationMasteryPicker();
  Object.keys(patch || {}).forEach(function(key) {
    picker[key] = patch[key];
  });
  var state = cultivationState();
  var candidates = cultivationMasteryOperatorCandidates().filter(function(c) {
    return c.inCatalog !== false;
  });
  if (state.masteryDraft && candidates.length) {
    var exists = candidates.some(function(item) { return item.id === state.masteryDraft.operator_id; });
    if (!exists) cultivationSyncMasteryDraftForOperator(state.masteryDraft, candidates[0].id, !!state.masteryDraft.id);
  }
  if (!cultivationSyncMasteryPickerDom()) cultivationRenderIfVisible();
  return picker;
}

function cultivationMasteryOperatorCandidates() {
  var state = cultivationState();
  var picker = cultivationMasteryPicker();
  var query = String(state.masteryQuery || '').trim().toLowerCase();
  var scan = cultivationOperatorScan();
  var ownedById = {};
  (scan.owned || []).forEach(function(entry) {
    if (entry && entry.id) ownedById[entry.id] = entry;
  });
  var planByOpId = {};
  (cultivationMastery().plans || []).forEach(function(plan, idx) {
    if (!plan || !plan.operator_id) return;
    if (!planByOpId[plan.operator_id] || (!plan.completed && planByOpId[plan.operator_id].completed)) {
      var isTraining = !plan.completed && plan.enabled !== false && (
        plan.status === 'training' || Number(plan.training_skill) > 0
      );
      var isPartial = !plan.completed && plan.enabled !== false && !isTraining && (
        plan.status === 'partial' ||
        (Array.isArray(plan.current_mastery) && plan.current_mastery.some(function(v) { return Number(v) > 0; }))
      );
      planByOpId[plan.operator_id] = {
        planId: String(plan.id || ''),
        queueIndex: idx,
        isTraining: isTraining,
        isPartial: isPartial,
        completed: !!plan.completed,
        enabled: plan.enabled !== false,
        statusLabel: String(plan.status_label || ''),
      };
    }
  });
  var operators = cultivationCatalog().operators || {};
  var seen = {};
  var allIds = Object.keys(operators).slice();
  Object.keys(ownedById).forEach(function(id) {
    if (!operators[id]) allIds.push(id);
  });
  var list = [];
  allIds.forEach(function(operatorId) {
    if (seen[operatorId]) return;
    seen[operatorId] = true;
    var meta = operators[operatorId] || {};
    var snap = ownedById[operatorId] || null;
    var rarity = Number(meta.rarity || (snap && snap.rarity)) || 6;
    var caps = Array.isArray(meta.max_levels) ? meta.max_levels : (CULTIVATION_DEFAULT_MAX_LEVELS[rarity] || [50, 80, 90]);
    if (!caps || caps.length < 3) return;
    var owned = !!snap;
    var masteryPlan = planByOpId[operatorId] || null;
    if (scan.available && picker.ownedOnly && !owned && !(masteryPlan && !masteryPlan.completed)) return;
    var profession = String(meta.profession || '');
    if (picker.profession && profession !== picker.profession) return;
    if (picker.rarity && String(rarity) !== String(picker.rarity)) return;
    var name = String(meta.name || (snap && snap.name) || operatorId);
    var profLabel = cultivationProfessionLabel(profession);
    if (query &&
        name.toLowerCase().indexOf(query) < 0 &&
        operatorId.toLowerCase().indexOf(query) < 0 &&
        profLabel.toLowerCase().indexOf(query) < 0) {
      return;
    }
    list.push({
      id: operatorId,
      name: name,
      rarity: rarity,
      profession: profession,
      owned: owned,
      inCatalog: !!operators[operatorId],
      elite: snap ? Number(snap.elite) : null,
      level: snap ? Number(snap.level) : null,
      masteryPlan: masteryPlan,
    });
  });
  list.sort(function(a, b) {
    var aActive = !!(a.masteryPlan && !a.masteryPlan.completed);
    var bActive = !!(b.masteryPlan && !b.masteryPlan.completed);
    if (aActive !== bActive) return aActive ? -1 : 1;
    if (aActive && bActive) {
      if (a.masteryPlan.isTraining !== b.masteryPlan.isTraining) {
        return a.masteryPlan.isTraining ? -1 : 1;
      }
      if (a.masteryPlan.queueIndex !== b.masteryPlan.queueIndex) {
        return a.masteryPlan.queueIndex - b.masteryPlan.queueIndex;
      }
    }
    if (a.owned !== b.owned) return a.owned ? -1 : 1;
    var aE2 = a.elite === 2 ? 1 : 0;
    var bE2 = b.elite === 2 ? 1 : 0;
    if (aE2 !== bE2) return bE2 - aE2;
    if (a.rarity !== b.rarity) return b.rarity - a.rarity;
    var aLv = a.level || 0;
    var bLv = b.level || 0;
    if (aLv !== bLv) return bLv - aLv;
    return a.name.localeCompare(b.name, 'zh-Hans-CN');
  });
  return list;
}

// ─── Mastery Material Sufficiency Prediction (using upper-layer inventory & recipes) ───

function cultivationFreshInventoryPool() {
  var raw = (cultivationData().inventory || {}).items || {};
  var pool = {};
  Object.keys(raw).forEach(function(itemId) {
    var count = Number(raw[itemId]) || 0;
    if (count > 0) pool[String(itemId)] = count;
  });
  return pool;
}

function cultivationWorkshopRecipeInputs(recipe) {
  if (!recipe) return null;
  if (recipe.station && recipe.station.kind && recipe.station.kind !== 'workshop') return null;
  var inputs = recipe.inputs || recipe.costs || null;
  if (!inputs || typeof inputs !== 'object' || !Object.keys(inputs).length) return null;
  return inputs;
}

function cultivationCopyPool(src) {
  var out = {};
  Object.keys(src || {}).forEach(function(k) {
    var v = Number(src[k]) || 0;
    if (v > 0) out[k] = v;
  });
  return out;
}

function cultivationAssignPool(target, src) {
  Object.keys(target).forEach(function(k) { delete target[k]; });
  Object.keys(src || {}).forEach(function(k) {
    var v = Number(src[k]) || 0;
    if (v > 0) target[k] = v;
  });
}

function cultivationTryAcquireWorkshopQty(targetId, qty, tempPool, recipes, craftBatches, depth) {
  if (qty <= 0) return true;
  if (depth > 12) return false;
  if (depth > 0) {
    var avail = Number(tempPool[targetId]) || 0;
    if (avail > 0) {
      var take = Math.min(avail, qty);
      tempPool[targetId] = avail - take;
      qty -= take;
    }
    if (qty <= 0) return true;
  }
  var recipe = recipes[targetId];
  var inputs = cultivationWorkshopRecipeInputs(recipe);
  if (!inputs) return false;
  var outCount = Math.max(1, Number(recipe.output_count || recipe.count) || 1);
  var batches = Math.ceil(qty / outCount);
  var produced = batches * outCount;
  var surplus = produced - qty;
  var inKeys = Object.keys(inputs);
  for (var i = 0; i < inKeys.length; i += 1) {
    var inId = inKeys[i];
    var inNeed = (Number(inputs[inId]) || 0) * batches;
    if (inNeed > 0 && !cultivationTryAcquireWorkshopQty(inId, inNeed, tempPool, recipes, craftBatches, depth + 1)) {
      return false;
    }
  }
  if (surplus > 0) {
    tempPool[targetId] = (Number(tempPool[targetId]) || 0) + surplus;
  }
  craftBatches[targetId] = (craftBatches[targetId] || 0) + batches;
  return true;
}

function cultivationExpandMissingSubs(targetId, qty, pool, recipes, missingMap, craftBatches, depth) {
  if (qty <= 0 || depth > 12) return;
  if (depth > 0) {
    var avail = Number(pool[targetId]) || 0;
    if (avail > 0) {
      var take = Math.min(avail, qty);
      pool[targetId] = avail - take;
      qty -= take;
    }
    if (qty <= 0) return;
  }
  var recipe = recipes[targetId];
  var inputs = cultivationWorkshopRecipeInputs(recipe);
  if (!inputs) {
    missingMap[targetId] = (missingMap[targetId] || 0) + qty;
    return;
  }
  var outCount = Math.max(1, Number(recipe.output_count || recipe.count) || 1);
  var batches = Math.ceil(qty / outCount);
  craftBatches[targetId] = (craftBatches[targetId] || 0) + batches;
  Object.keys(inputs).forEach(function(inId) {
    var inNeed = (Number(inputs[inId]) || 0) * batches;
    if (inNeed > 0) {
      cultivationExpandMissingSubs(inId, inNeed, pool, recipes, missingMap, craftBatches, depth + 1);
    }
  });
}

function cultivationPredictMasteryMaterials(operatorId, targetMastery, currentMastery, sharedPool) {
  if (operatorId && typeof operatorId === 'object') {
    var draftObj = operatorId;
    sharedPool = targetMastery || null;
    currentMastery = draftObj.current_mastery || [0, 0, 0];
    targetMastery = draftObj.skill_mastery || [0, 0, 0];
    operatorId = draftObj.operator_id || '';
  }
  var meta = cultivationOperatorEntry(operatorId) || {};
  var masteryMeta = meta.mastery || {};
  var skillsMeta = Array.isArray(masteryMeta.skills) ? masteryMeta.skills : [];
  var targets = Array.isArray(targetMastery) ? targetMastery : [0, 0, 0];
  var current = Array.isArray(currentMastery) ? currentMastery : [0, 0, 0];
  var hasTarget = targets.some(function(v, i) { return (Number(v) || 0) > (Number(current[i]) || 0); });
  if (!hasTarget) {
    return {status: 'satisfied', direct: [], crafts: [], missing: [], stepLabels: [], steps: []};
  }
  if (!skillsMeta.length) {
    return {status: 'no_data', direct: [], crafts: [], missing: [], stepLabels: [], steps: []};
  }
  var directNeed = {};
  var stepLabels = [];
  var rawSteps = [];
  for (var i = 0; i < 3; i += 1) {
    var cur = Math.max(0, Math.min(3, Number(current[i]) || 0));
    var tgt = Math.max(0, Math.min(3, Number(targets[i]) || 0));
    if (tgt <= cur) continue;
    var sk = skillsMeta[i] || {};
    var skName = sk.name ? ((i + 1) + '技能「' + sk.name + '」') : ((i + 1) + '技能');
    stepLabels.push(skName + ' 专' + cur + '→专' + tgt);
    var costsByLv = sk.costs || {};
    for (var lv = cur + 1; lv <= tgt; lv += 1) {
      var lvCosts = costsByLv[String(lv)] || {};
      var stepCostMap = {};
      Object.keys(lvCosts).forEach(function(itemId) {
        var c = Number(lvCosts[itemId]) || 0;
        if (c > 0) {
          directNeed[itemId] = (directNeed[itemId] || 0) + c;
          stepCostMap[itemId] = c;
        }
      });
      rawSteps.push({
        label: (i + 1) + '技能 专' + lv,
        fullLabel: skName + ' 专' + lv,
        costs: stepCostMap,
      });
    }
  }
  var needKeys = Object.keys(directNeed);
  if (!needKeys.length) {
    return {status: 'no_data', direct: [], crafts: [], missing: [], stepLabels: stepLabels, steps: []};
  }

  var pool = sharedPool || cultivationFreshInventoryPool();
  var recipes = cultivationCatalog().recipes || {};

  // Step-by-step sequential readiness preview on a snapshot of pool
  var stepPool = cultivationCopyPool(pool);
  var steps = rawSteps.map(function(st) {
    var usedCraft = false;
    var lackItems = [];
    Object.keys(st.costs).forEach(function(itemId) {
      var need = st.costs[itemId];
      var stock = Number(stepPool[itemId]) || 0;
      var take = Math.min(stock, need);
      stepPool[itemId] = stock - take;
      var rem = need - take;
      if (rem <= 0) return;
      var crafted = 0;
      while (crafted < rem) {
        var tmp = cultivationCopyPool(stepPool);
        var dummyCrafts = {};
        if (cultivationTryAcquireWorkshopQty(itemId, 1, tmp, recipes, dummyCrafts, 0)) {
          cultivationAssignPool(stepPool, tmp);
          var r = recipes[itemId];
          var outC = Math.max(1, Number((r && (r.output_count || r.count)) || 1));
          crafted += Math.min(outC, rem - crafted);
          usedCraft = true;
        } else {
          break;
        }
      }
      if (crafted < rem) {
        lackItems.push(cultivationItemName(itemId) + '×' + (rem - crafted));
      }
    });
    return {
      label: st.label,
      fullLabel: st.fullLabel,
      status: lackItems.length ? 'insufficient' : (usedCraft ? 'craftable' : 'ready'),
      lackText: lackItems.join('、'),
    };
  });

  // Pass 1: Deduct direct stock for all direct items first
  var directList = needKeys.map(function(itemId) {
    var need = directNeed[itemId];
    var stock = Number(pool[itemId]) || 0;
    var stockUsed = Math.min(stock, need);
    pool[itemId] = stock - stockUsed;
    var rem = need - stockUsed;
    return {
      id: itemId,
      name: cultivationItemName(itemId),
      need: need,
      stock: stock,
      stockUsed: stockUsed,
      rem: rem,
      crafted: 0,
      shortfall: rem,
      status: rem === 0 ? 'ready' : 'insufficient',
      inputsText: '',
      missingSubs: [],
    };
  });

  // Pass 2: For items with rem > 0, synthesize unit-by-unit from lower-tier stock
  var globalCraftBatches = {};
  var globalMissingMap = {};
  directList.forEach(function(item) {
    if (item.rem <= 0) return;
    var recipe = recipes[item.id];
    var rInputs = cultivationWorkshopRecipeInputs(recipe);
    if (!rInputs) {
      item.crafted = 0;
      item.shortfall = item.rem;
      item.status = 'insufficient';
      item.missingSubs = [{id: item.id, name: item.name, count: item.rem}];
      globalMissingMap[item.id] = (globalMissingMap[item.id] || 0) + item.rem;
      return;
    }
    var outCount = Math.max(1, Number(recipe.output_count || recipe.count) || 1);
    var itemBatches = 0;
    var itemSubCrafts = {};
    while (item.crafted < item.rem) {
      var tempPool = cultivationCopyPool(pool);
      var unitCrafts = {};
      if (cultivationTryAcquireWorkshopQty(item.id, 1, tempPool, recipes, unitCrafts, 0)) {
        cultivationAssignPool(pool, tempPool);
        var gained = Math.min(outCount, item.rem - item.crafted);
        item.crafted += gained;
        itemBatches += 1;
        Object.keys(unitCrafts).forEach(function(cid) {
          globalCraftBatches[cid] = (globalCraftBatches[cid] || 0) + unitCrafts[cid];
          if (cid !== item.id) {
            itemSubCrafts[cid] = (itemSubCrafts[cid] || 0) + unitCrafts[cid];
          }
        });
      } else {
        break;
      }
    }
    item.shortfall = item.rem - item.crafted;
    if (itemBatches > 0) {
      var parts = Object.keys(rInputs).map(function(inId) {
        return cultivationItemName(inId) + ' ×' + ((Number(rInputs[inId]) || 0) * itemBatches);
      });
      item.inputsText = parts.join(' + ');
      var subParts = Object.keys(itemSubCrafts).map(function(cid) {
        var subR = recipes[cid] || {};
        var subOut = Math.max(1, Number(subR.output_count || subR.count) || 1);
        return cultivationItemName(cid) + ' ×' + (itemSubCrafts[cid] * subOut);
      });
      item.subCraftsText = subParts.join('、');
    }
    if (item.shortfall === 0) {
      item.status = 'craftable';
    } else {
      item.status = 'insufficient';
      var itemMissMap = {};
      cultivationExpandMissingSubs(item.id, item.shortfall, pool, recipes, itemMissMap, globalCraftBatches, 0);
      item.missingSubs = Object.keys(itemMissMap).map(function(mid) {
        globalMissingMap[mid] = (globalMissingMap[mid] || 0) + itemMissMap[mid];
        return {id: mid, name: cultivationItemName(mid), count: itemMissMap[mid]};
      });
    }
  });

  // Sort directList: insufficient (red) FIRST, craftable (blue) SECOND, ready (green) THIRD
  var statusOrder = {insufficient: 0, craftable: 1, ready: 2};
  directList.sort(function(a, b) {
    var oa = statusOrder[a.status] !== undefined ? statusOrder[a.status] : 9;
    var ob = statusOrder[b.status] !== undefined ? statusOrder[b.status] : 9;
    if (oa !== ob) return oa - ob;
    return b.need - a.need;
  });

  var crafts = Object.keys(globalCraftBatches).map(function(id) {
    var batches = globalCraftBatches[id];
    var recipe = recipes[id] || {};
    var rInputs = cultivationWorkshopRecipeInputs(recipe) || {};
    var outCount = Math.max(1, Number(recipe.output_count || recipe.count) || 1);
    var parts = Object.keys(rInputs).map(function(inId) {
      return cultivationItemName(inId) + ' ×' + ((Number(rInputs[inId]) || 0) * batches);
    });
    return {
      id: id,
      name: cultivationItemName(id),
      count: batches * outCount,
      batches: batches,
      inputsText: parts.join(' + '),
    };
  });
  var missing = Object.keys(globalMissingMap).map(function(id) {
    return {id: id, name: cultivationItemName(id), count: globalMissingMap[id]};
  });

  var hasInsufficient = directList.some(function(d) { return d.status === 'insufficient'; });
  var hasCraftable = directList.some(function(d) { return d.status === 'craftable'; });
  var status = hasInsufficient ? 'insufficient' : (hasCraftable ? 'craftable' : 'ready');
  return {
    status: status,
    direct: directList,
    crafts: crafts,
    missing: missing,
    stepLabels: stepLabels,
    steps: steps,
  };
}

function renderCultivationMasteryPredictionBox(pred) {
  if (pred && !pred.status && pred.operator_id !== undefined) {
    pred = cultivationPredictMasteryMaterials(pred);
  }
  if (!pred || pred.status === 'no_data') {
    return '<div class="cult-mat-box">暂未收录该干员的详细专精材料表（仍可直接提交由 MaaCore 在游戏内自动识别并合成）。</div>';
  }
  if (pred.status === 'satisfied') {
    return '<div class="cult-mat-box is-ok"><b class="txt-ok">所选技能已达到目标专精等级</b></div>';
  }
  var invScan = cultivationInventoryScan();
  var invNote = invScan.available
    ? '（基于 ' + esc(cultivationFormatTime(invScan.scanned_at) || '最近') + ' 仓库库存预测）'
    : '（当前尚未识别仓库，按 0 库存预测；请先点击上方“库存识别”）';
  var okCount = 0;
  var craftCount = 0;
  var lackCount = 0;
  (pred.direct || []).forEach(function(d) {
    if (d.status === 'insufficient') lackCount += 1;
    else if (d.status === 'craftable') craftCount += 1;
    else okCount += 1;
  });

  var boxClass = pred.status === 'ready' ? 'cult-mat-box is-ok'
    : (pred.status === 'craftable' ? 'cult-mat-box is-craft' : 'cult-mat-box is-lack');
  var headline = pred.status === 'ready'
    ? '<span class="cult-mat-headline txt-ok"><b>库存材料充足（全部 ' + okCount + ' 项现成够用，无需合成，可直接进训练室专精）</b></span> ' + invNote
    : (pred.status === 'craftable'
      ? '<span class="cult-mat-headline txt-craft"><b>库存够合成 · 合成后全部充足</b></span>' +
        '<span>（现成充足 <b>' + okCount + '</b> 项 + <b class="txt-craft">合成后充足 ' + craftCount + ' 项</b>，无需刷图，可由 OperProgress 在加工站自动递归合成）</span> ' + invNote
      : '<span class="cult-mat-headline txt-lack"><b>材料不足提醒：算上加工站下位合成后，仍有 ' + lackCount + ' 项专精材料不足（已标红置顶）</b></span> ' + invNote);

  var missingBannerHtml = pred.missing.length
    ? '<div class="cult-mat-missing-bar">' +
        '<b class="txt-lack">需先刷取补充的基础/下位材料：</b>' +
        pred.missing.map(function(m) {
          return '<span class="cult-lack-pill">缺 ' + esc(m.name) + ' ×' + m.count + '</span>';
        }).join('') +
      '</div>'
    : '';

  var cardsHtml = '<div class="cult-mat-grid">' + (pred.direct || []).map(function(item) {
    if (item.status === 'insufficient') {
      var haveTotal = item.stockUsed + item.crafted;
      var missSubsLine = (item.missingSubs && item.missingSubs.length)
        ? '<div class="cult-mat-item-lack" style="margin-top:2px">缺下位原料：' + item.missingSubs.map(function(m) {
            return '<span class="cult-lack-pill">缺 ' + esc(m.name) + ' ×' + m.count + '</span>';
          }).join('') + '</div>'
        : '';
      return '<div class="cult-mat-item is-lack">' +
        '<div class="cult-mat-item-head">' +
          '<span class="txt-lack">' + esc(item.name) + ' ×' + item.need + '</span>' +
          '<span class="cult-mat-badge is-lack">合成后仍缺 ' + item.shortfall + '</span>' +
        '</div>' +
        '<div class="cult-mat-item-lack">仓库现成 ' + item.stockUsed + '（直缺 ' + item.rem + '）· 下位可合 +' + item.crafted +
          ' → <span style="text-decoration:underline">合计 ' + haveTotal + '/' + item.need + '（仍缺 ' + item.shortfall + '）</span></div>' +
        missSubsLine +
      '</div>';
    }
    if (item.status === 'craftable') {
      return '<div class="cult-mat-item is-craft">' +
        '<div class="cult-mat-item-head">' +
          '<span>' + esc(item.name) + ' ×' + item.need + '</span>' +
          '<span class="cult-mat-badge is-craft">合成后充足</span>' +
        '</div>' +
        '<div class="cult-mat-item-sub">仓库现成 <b>' + item.stockUsed + '</b>（<span class="txt-lack">直缺 ' + item.rem + '</span>）→ ' +
          '<b class="txt-ok">可合成 +' + item.crafted + '（合成后充足 ' + item.need + '/' + item.need + '）</b></div>' +
        (item.inputsText ? '<div class="cult-mat-item-sub">合成消耗：' + esc(item.inputsText) + '</div>' : '') +
        (item.subCraftsText ? '<div class="cult-mat-item-sub txt-craft">' + (typeof svgIcon === 'function' ? svgIcon('branch', 'icon icon-xs') + ' ' : '') + '含下位递归合成：' + esc(item.subCraftsText) + '（下位均充足）</div>' : '') +
      '</div>';
    }
    return '<div class="cult-mat-item is-ok">' +
      '<div class="cult-mat-item-head">' +
        '<span>' + esc(item.name) + ' ×' + item.need + '</span>' +
        '<span class="cult-mat-badge is-ok">现成充足</span>' +
      '</div>' +
      '<div class="cult-mat-item-sub">仓库现成 <b class="txt-ok">' + item.stock + '</b> / 需 ' + item.need +
        '（无需合成，余 ' + Math.max(0, item.stock - item.need) + '）</div>' +
    '</div>';
  }).join('') + '</div>';

  var stepBarHtml = (pred.steps && pred.steps.length)
    ? '<div class="cult-step-bar"><span class="cult-step-label">分阶可用性预测：</span>' +
      pred.steps.map(function(st) {
        if (st.status === 'insufficient') {
          return '<span class="cult-lack-pill">' + esc(st.label) + '：缺 ' + esc(st.lackText) + '</span>';
        }
        if (st.status === 'craftable') {
          return '<span class="cult-craft-pill">' + esc(st.label) + '：合成后充足</span>';
        }
        return '<span class="cult-ok-pill">' + esc(st.label) + '：现成充足</span>';
      }).join('') + '</div>'
    : '';

  return '<div class="' + boxClass + '">' +
    '<div>' + headline + '</div>' +
    missingBannerHtml +
    cardsHtml +
    stepBarHtml +
  '</div>';
}

async function saveCultivationMasterySettings(enabled) {
  var state = cultivationState();
  if (state.masterySaving) return false;
  state.masterySaving = true;
  state.masteryError = '';
  state.masteryNotice = '';
  state.fetchSeq += 1;
  cultivationRenderIfVisible();
  try {
    var response = await apiResponse('cultivation/mastery-settings', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        enabled: !!enabled,
        revision: (state.data || {}).revision,
      }),
    });
    if (!response.ok) {
      state.masteryError = cultivationErrorText(response.data) || '专精设置保存失败';
      return false;
    }
    var readData = await cultivationReadBack();
    if (!readData || !readData.mastery || !!readData.mastery.enabled !== !!enabled) {
      state.masteryError = '专精设置保存后读回不一致，请刷新重试';
      return false;
    }
    applyCultivationPayload(readData, {preserveDraft: true, keepMessages: true});
    state.pollFingerprint = cultivationFingerprint(readData);
    state.masteryNotice = enabled
      ? '已开启随日常收尾自动推进技能专精'
      : '已关闭随日常收尾自动推进技能专精';
    return true;
  } finally {
    state.masterySaving = false;
    cultivationRenderIfVisible();
  }
}

async function saveCultivationMasteryFastSettings(fastEnabled) {
  var state = cultivationState();
  if (state.masterySaving) return false;
  state.masterySaving = true;
  state.masteryError = '';
  state.masteryNotice = '';
  state.fetchSeq += 1;
  cultivationRenderIfVisible();
  try {
    var response = await apiResponse('cultivation/mastery-settings', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        fast_enabled: !!fastEnabled,
        revision: (state.data || {}).revision,
      }),
    });
    if (!response.ok) {
      state.masteryError = cultivationErrorText(response.data) || '快速专精设置保存失败';
      return false;
    }
    var readData = await cultivationReadBack();
    var savedFs = readData && readData.mastery && readData.mastery.fast_schedule;
    if (!readData || !readData.mastery || !savedFs || !!savedFs.enabled !== !!fastEnabled) {
      state.masteryError = '快速专精设置保存后读回不一致，请刷新重试';
      return false;
    }
    applyCultivationPayload(readData, {preserveDraft: true, keepMessages: true});
    state.pollFingerprint = cultivationFingerprint(readData);
    state.masteryNotice = fastEnabled
      ? (readData.mastery.enabled
        ? '已开启快速专精自动续训（已按当前进度完成排期）'
        : '已保存快速专精开关（需同时开启上方「自动推进开关」才能生效）')
      : '已关闭快速专精自动续训（已解除待唤醒排期）';
    return true;
  } finally {
    state.masterySaving = false;
    cultivationRenderIfVisible();
  }
}

async function runCultivationMasteryScheduleAction(action) {
  var state = cultivationState();
  if (state.masterySaving || state.masteryBusyId) return false;
  if (action !== 'cancel' && action !== 'replan') return false;
  state.masterySaving = true;
  state.masteryError = '';
  state.masteryNotice = '';
  state.fetchSeq += 1;
  cultivationRenderIfVisible();
  try {
    var response = await apiResponse('cultivation/mastery-schedule', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        action: action,
        revision: (state.data || {}).revision,
      }),
    });
    if (!response.ok || (response.data && response.data.ok === false)) {
      state.masteryError = cultivationErrorText(response.data) ||
        (action === 'cancel' ? '跳过本次唤醒失败' : '重新排期失败');
      return false;
    }
    var readData = await cultivationReadBack();
    if (!readData || !readData.mastery) {
      state.masteryError = '排期状态读回失败，请刷新确认';
      return false;
    }
    applyCultivationPayload(readData, {preserveDraft: true, keepMessages: true});
    state.pollFingerprint = cultivationFingerprint(readData);
    state.masteryNotice = action === 'cancel'
      ? '已跳过本次快速专精唤醒（不影响后续常规日常与下阶排期）'
      : '已重新计算快速专精排期';
    return true;
  } finally {
    state.masterySaving = false;
    cultivationRenderIfVisible();
  }
}

async function saveCultivationMasteryPlan() {
  var state = cultivationState();
  if (state.masterySaving) return false;
  var draft = state.masteryDraft;
  if (!draft) return false;
  var targets = Array.isArray(draft.skill_mastery) ? draft.skill_mastery.map(function(v) {
    return Math.max(0, Math.min(3, parseInt(v, 10) || 0));
  }) : [0, 0, 0];
  if (!draft.operator_id) {
    state.masteryError = '请选择需要专精的干员';
    cultivationRenderIfVisible();
    return false;
  }
  if (!cultivationOperatorEntry(draft.operator_id)) {
    state.masteryError = '培养目录暂未收录该干员，请先点击“更新 MAA”同步最新目录';
    cultivationRenderIfVisible();
    return false;
  }
  if (targets.length !== 3 || targets.every(function(v) { return v === 0; })) {
    state.masteryError = '1~3 技能目标专精等级至少需有一项大于 0';
    cultivationRenderIfVisible();
    return false;
  }
  state.masterySaving = true;
  state.masteryError = '';
  state.masteryNotice = '';
  state.fetchSeq += 1;
  cultivationRenderIfVisible();
  try {
    var body = {
      operator_id: draft.operator_id,
      skill_mastery: targets,
      auto_skill_level_7: draft.auto_skill_level_7 !== false,
      revision: (state.data || {}).revision,
    };
    if (draft.id) body.id = draft.id;
    if (draft.completed) {
      body.completed = false;
      body.enabled = true;
    }
    var response = await apiResponse('cultivation/mastery-plan', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body),
    });
    if (!response.ok) {
      state.masteryError = cultivationErrorText(response.data) || '专精计划保存失败';
      return false;
    }
    var readData = await cultivationReadBack();
    if (!readData || !readData.mastery || !Array.isArray(readData.mastery.plans)) {
      state.masteryError = '专精计划读回失败，草稿已保留';
      return false;
    }
    var matched = readData.mastery.plans.some(function(p) {
      return p && p.operator_id === draft.operator_id &&
        Array.isArray(p.skill_mastery) &&
        p.skill_mastery[0] === targets[0] &&
        p.skill_mastery[1] === targets[1] &&
        p.skill_mastery[2] === targets[2];
    });
    if (!matched) {
      state.masteryError = '专精计划保存后读回与提交不一致，草稿已保留';
      return false;
    }
    applyCultivationPayload(readData, {preserveDraft: true, keepMessages: true});
    state.masteryDraft = null;
    state.masteryNotice = '专精计划已保存';
    return true;
  } finally {
    state.masterySaving = false;
    cultivationRenderIfVisible();
  }
}

async function setCultivationMasteryPlanState(planId, patch) {
  var state = cultivationState();
  if (state.masteryBusyId) return false;
  state.masteryBusyId = String(planId || '__auto__');
  state.masteryError = '';
  state.masteryNotice = '';
  state.fetchSeq += 1;
  cultivationRenderIfVisible();
  try {
    var base = {revision: (state.data || {}).revision};
    if (planId) base.id = planId;
    var body = Object.assign(base, patch || {});
    var response = await apiResponse('cultivation/mastery-plan-state', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body),
    });
    if (!response.ok) {
      state.masteryError = cultivationErrorText(response.data) || '专精计划状态更新失败';
      return false;
    }
    var readData = await cultivationReadBack();
    if (!readData || !readData.mastery || !Array.isArray(readData.mastery.plans)) {
      state.masteryError = '专精计划状态读回失败';
      return false;
    }
    applyCultivationPayload(readData, {preserveDraft: true, keepMessages: true});
    state.masteryNotice = patch && patch.delete ? '专精计划已删除'
      : (patch && patch.move === 'auto' ? '已按专精状态自动排序（专精中置顶）'
      : (patch && patch.move ? '专精计划顺序已调整'
      : (patch && patch.completed ? '专精计划已标记完成'
      : (patch && patch.enabled === false ? '专精计划已暂停' : '专精计划已恢复'))));
    return true;
  } finally {
    state.masteryBusyId = '';
    cultivationRenderIfVisible();
  }
}

async function startCultivationMasteryRun() {
  var state = cultivationState();
  if (state.runPending) return false;
  state.runPending = true;
  state.masteryError = '';
  state.masteryNotice = '';
  state.fetchSeq += 1;
  cultivationRenderIfVisible();
  try {
    var response = await apiResponse('cultivation/mastery-run', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: '{}',
    });
    if (!response.ok || !response.data || response.data.ok === false) {
      state.masteryError = cultivationErrorText(response.data) || '技能专精未能启动';
      return false;
    }
    state.masteryNotice = '技能专精任务已启动（含训练室升级与加工站自动合成）';
    await loadCultivation({preserveDraft: true});
    return true;
  } finally {
    state.runPending = false;
    cultivationRenderIfVisible();
  }
}

function cultivationMasterySkillLabel(level) {
  var n = Number(level) || 0;
  if (n === 1) return '专精一';
  if (n === 2) return '专精二';
  if (n === 3) return '专精三';
  return '不专精';
}

function renderCultivationMasteryAvatarGrid(candidates) {
  var state = cultivationState();
  var list = Array.isArray(candidates) ? candidates : cultivationMasteryOperatorCandidates();
  if (!list.length) {
    return '<div class="cult-empty" style="margin-top:10px">没有符合筛选条件的可精二干员（可尝试取消“只看已拥有”或清空搜索词）。</div>';
  }
  var selectedId = state.masteryDraft ? String(state.masteryDraft.operator_id || '') : '';
  return '<div class="cult-picker" id="cultMasteryAvatarGrid" style="max-height:270px;margin-top:10px">' +
    list.map(function(entry) {
      var isSelected = selectedId === entry.id;
      var cls = 'cult-mastery-card' + (isSelected ? ' is-selected' : '');
      var levelText = entry.owned
        ? ('精英' + entry.elite + ' ' + entry.level + '级')
        : '图鉴未拥有';
      var badge = entry.inCatalog === false
        ? '<span class="cult-tag">目录待更新</span>'
        : (entry.elite === 2
          ? '<span class="cult-tag is-ready">精二</span>'
          : (entry.owned ? '<span class="cult-tag">已拥有</span>' : '<span class="cult-tag">图鉴</span>'));
      var planBadge = '';
      if (entry.masteryPlan && !entry.masteryPlan.completed) {
        if (entry.masteryPlan.isTraining) {
          planBadge = '<span class="cult-tag is-craft">专精中 #' + (entry.masteryPlan.queueIndex + 1) + '</span>';
        } else if (!entry.masteryPlan.enabled) {
          planBadge = '<span class="cult-tag">暂停队列 #' + (entry.masteryPlan.queueIndex + 1) + '</span>';
        } else {
          planBadge = '<span class="cult-tag is-craft">队列 #' + (entry.masteryPlan.queueIndex + 1) + '</span>';
        }
      } else if (entry.masteryPlan && entry.masteryPlan.completed) {
        planBadge = '<span class="cult-tag is-ready">已专精</span>';
      }
      var missingCatalog = entry.inCatalog === false;
      var actionAttr = missingCatalog
        ? ' disabled title="培养目录暂未收录该干员，请先点击“更新 MAA”同步最新目录"'
        : ' onclick="cultivationMasteryPickOperator(\'' + esc(entry.id) + '\')"';
      return '<button type="button" class="' + cls + '"' + actionAttr + '>' +
        '<div class="cult-pick-head">' +
          cultivationAvatarHtml(entry.id, entry.name) +
          '<div class="cult-pick-info"><div class="cult-pick-title-row"><span class="cult-pick-name">' + esc(entry.name) + '</span>' + badge + planBadge + '</div>' +
          '<div class="cult-pick-meta">' + esc(entry.rarity + '星 · ' + cultivationProfessionLabel(entry.profession)) + '</div>' +
          '<div class="cult-pick-meta">' + esc(levelText) + '</div></div>' +
        '</div>' +
      '</button>';
    }).join('') +
  '</div>';
}

function renderCultivationMasteryFilterBar() {
  var state = cultivationState();
  var picker = cultivationMasteryPicker();
  var scan = cultivationOperatorScan();
  var profOpts = ['<option value=""' + (picker.profession ? '' : ' selected') + '>全部职业</option>'];
  CULTIVATION_PROFESSIONS.forEach(function(pair) {
    profOpts.push('<option value="' + esc(pair[0]) + '"' +
      (picker.profession === pair[0] ? ' selected' : '') + '>' + esc(pair[1]) + '</option>');
  });
  var rarityOpts = ['<option value=""' + (picker.rarity ? '' : ' selected') + '>全部星级</option>'];
  [6, 5, 4].forEach(function(r) {
    rarityOpts.push('<option value="' + r + '"' +
      (String(picker.rarity) === String(r) ? ' selected' : '') + '>' + r + '星</option>');
  });
  return '<div class="cult-toolbar" style="margin-top:10px">' +
    '<div class="cult-field"><label>筛选干员名称 / 职业</label>' +
      '<input id="cultMasterySearch" type="search" value="' + esc(state.masteryQuery || '') + '" ' +
      'placeholder="输入干员名称实时筛选头像（不跳页）" oninput="cultivationSetMasterySearch(this.value)"></div>' +
    '<div class="cult-field"><label>职业</label>' +
      '<select id="cultMasteryProfession" onchange="cultivationSetMasteryFilters({profession:this.value})">' +
      profOpts.join('') + '</select></div>' +
    '<div class="cult-field"><label>星级（可精二）</label>' +
      '<select id="cultMasteryRarity" onchange="cultivationSetMasteryFilters({rarity:this.value})">' +
      rarityOpts.join('') + '</select></div>' +
    (scan.available ? (
      '<label class="cult-switch"><input type="checkbox" id="cultMasteryOwnedOnly" ' +
      (picker.ownedOnly ? 'checked' : '') +
      ' onchange="cultivationSetMasteryFilters({ownedOnly:this.checked})"><span>只看已拥有干员（' +
      (scan.owned ? scan.owned.length : 0) + ' 名）</span></label>'
    ) : '') +
  '</div>';
}

function cultivationMasteryWaitingElite(operatorId) {
  var opId = String(operatorId || '');
  if (!opId) return {waiting: false, elite: null, promotingNow: false};
  var scan = cultivationOperatorScan();
  if (!scan.available || scan.stale === true) {
    return {waiting: false, elite: null, promotingNow: false};
  }
  var snap = cultivationSnapshotEntry(opId);
  if (!snap || typeof snap.elite !== 'number') {
    return {waiting: false, elite: null, promotingNow: false};
  }
  var curElite = Number(snap.elite) || 0;
  if (curElite >= 2) {
    return {waiting: false, elite: curElite, promotingNow: false};
  }
  var settings = cultivationSettings();
  var promotingNow = false;
  if (settings.enabled && settings.auto_elite) {
    promotingNow = cultivationReadyEliteGoals().some(function(goal) {
      if (!goal || goal.operator_id !== opId) return false;
      var entry = cultivationPlanGoalEntry(goal.id);
      var promo = entry && entry.promotion;
      return !!(promo && Number(promo.verified_ready_elite) === 2);
    });
  }
  return {waiting: true, elite: curElite, promotingNow: promotingNow};
}

function renderCultivationMasteryDraftForm(draft, precomputedCandidates) {
  var state = cultivationState();
  var rawCandidates = Array.isArray(precomputedCandidates) ? precomputedCandidates : cultivationMasteryOperatorCandidates();
  var candidates = rawCandidates.filter(function(entry) { return entry && entry.inCatalog !== false; });
  var opOptions = candidates.map(function(entry) {
    var prefix = '';
    if (entry.masteryPlan && !entry.masteryPlan.completed) {
      prefix = entry.masteryPlan.isTraining
        ? ('[专精中 #' + (entry.masteryPlan.queueIndex + 1) + '] ')
        : ('[队列 #' + (entry.masteryPlan.queueIndex + 1) + '] ');
    }
    var suffix = entry.owned
      ? '（已拥有 · 精英' + entry.elite + ' ' + entry.level + '级）'
      : '（图鉴 · ' + entry.rarity + '星）';
    return '<option value="' + esc(entry.id) + '"' +
      (entry.id === draft.operator_id ? ' selected' : '') + '>' +
      esc(prefix + entry.name + ' · ' + cultivationProfessionLabel(entry.profession) + suffix) + '</option>';
  }).join('');
  if (!opOptions) {
    opOptions = '<option value="">没有符合筛选条件的可精二干员</option>';
  }
  var opMeta = cultivationOperatorEntry(draft.operator_id) || {};
  var skillsMeta = (opMeta.mastery && Array.isArray(opMeta.mastery.skills)) ? opMeta.mastery.skills : [];
  var skillSelects = [0, 1, 2].map(function(idx) {
    var currentVal = Number((draft.skill_mastery || [])[idx]) || 0;
    var skEntry = skillsMeta[idx] || null;
    var skTitle = (idx + 1) + ' 技能目标' + (skEntry && skEntry.name ? (' · ' + skEntry.name) : '');
    var opts = [0, 1, 2, 3].map(function(val) {
      return '<option value="' + val + '"' + (currentVal === val ? ' selected' : '') + '>' +
        cultivationMasterySkillLabel(val) + '</option>';
    }).join('');
    return '<div class="cult-field"><label>' + esc(skTitle) + '</label>' +
      '<select id="cultMasteryS' + (idx + 1) + '" onchange="cultivationMasteryDraftField(\'skill_' + idx + '\', this.value)">' +
      opts + '</select></div>';
  }).join('');
  var opName = opMeta.name || cultivationOperatorName(draft.operator_id, null);
  var draftWait = cultivationMasteryWaitingElite(draft.operator_id);
  var draftWaitHtml = draftWait.waiting
    ? '<div class="cult-note" style="margin-top:8px">当前练度为精英 ' + draftWait.elite +
      '：可直接保存入队，日常收尾将自动等待精英 2 后再无缝衔接升 7 级与专精（不空跑、不提前消耗材料）。</div>'
    : '';
  var pred = cultivationPredictMasteryMaterials(
    draft.operator_id,
    draft.skill_mastery || [0, 0, 3],
    draft.current_mastery || [0, 0, 0],
    null
  );

  return '<div class="cult-subpane">' +
    '<div class="cult-pick-head" style="margin-bottom:8px">' +
      (draft.operator_id ? cultivationAvatarHtml(draft.operator_id, opName) : '') +
      '<div class="cult-section-title" style="margin-bottom:0">' +
        (draft.id ? '编辑技能专精计划' : '配置技能专精目标') +
        (draft.operator_id ? (' · ' + esc(opName)) : '') +
      '</div>' +
    '</div>' +
    '<div class="cult-toolbar" style="margin-top:10px">' +
      '<div class="cult-field"><label>当前选中干员（可点击上方头像切换）</label>' +
        '<select id="cultMasteryOperator" onchange="cultivationMasteryDraftField(\'operator_id\', this.value)">' +
        opOptions + '</select></div>' +
      skillSelects +
      '<div class="cult-field"><label>前置普通技能</label>' +
        '<label class="cult-switch"><input type="checkbox" id="cultMasteryAutoLv7" ' +
        (draft.auto_skill_level_7 !== false ? 'checked' : '') +
        ' onchange="cultivationMasteryDraftField(\'auto_skill_level_7\', this.checked)">' +
        '<span>未满 7 级时先自动升至普通技能 7 级</span></label></div>' +
    '</div>' +
    draftWaitHtml +
    '<div id="cultMasteryPredictionMount">' + renderCultivationMasteryPredictionBox(pred) + '</div>' +
    '<div class="cult-actions" style="margin-top:12px">' +
      '<button class="btn btn-p" id="cultMasterySaveBtn" onclick="saveCultivationMasteryPlan()" ' +
      (state.masterySaving ? 'disabled' : '') + '>保存专精计划</button>' +
      '<button class="btn" onclick="cultivationCloseMasteryDraft()">收起配置表单</button>' +
    '</div>' +
  '</div>';
}

function renderCultivationMasteryPlanRow(plan, index, sharedPool, totalCount) {
  var state = cultivationState();
  var total = typeof totalCount === 'number' ? totalCount : ((cultivationMastery().plans || []).length || 1);
  var name = plan.operator_name || cultivationOperatorName(plan.operator_id, null);
  var targets = Array.isArray(plan.skill_mastery) ? plan.skill_mastery : [0, 0, 0];
  var current = Array.isArray(plan.current_mastery) ? plan.current_mastery : [0, 0, 0];
  var targetParts = [];
  var currentParts = [];
  for (var i = 0; i < 3; i += 1) {
    var tgt = Number(targets[i]) || 0;
    var cur = Number(current[i]) || 0;
    if (tgt > 0) {
      targetParts.push((i + 1) + '技能→' + cultivationMasterySkillLabel(tgt));
      currentParts.push((i + 1) + '技能: 专' + cur + '/' + tgt);
    }
  }
  var isTraining = !plan.completed && plan.enabled !== false && (
    plan.status === 'training' || Number(plan.training_skill) > 0
  );
  var waitElite = (!plan.completed && plan.enabled !== false)
    ? cultivationMasteryWaitingElite(plan.operator_id)
    : {waiting: false, elite: null, promotingNow: false};
  var statusLabel = plan.completed ? '已完成'
    : (plan.enabled === false ? '已暂停'
      : (waitElite.waiting
        ? (waitElite.promotingNow ? '待本轮精二衔接' : ('等待精二（当前精' + waitElite.elite + '）'))
        : (plan.status_label || '待执行')));
  var tagClass = 'cult-tag' + (plan.completed ? ' is-ready' : ((isTraining || waitElite.promotingNow) ? ' is-craft' : ''));
  var waitEliteLine = waitElite.waiting
    ? '<div class="cult-goal-meta">' + (waitElite.promotingNow
        ? '精英 2 材料已齐：下次自动执行将先晋升精英 2，并在同轮自动衔接升 7 级与专精。'
        : '精二门禁：当前未达精英 2，日常收尾自动跳过（不空跑报错、不提前在精一消耗材料升 7 级）；精二后自动衔接（手动精二请先点「库存识别」）。') +
      '</div>'
    : '';
  var trainingLine = (!plan.completed && Number(plan.training_skill) > 0)
    ? '<div class="cult-goal-meta">训练室进度：正在训练 ' + Number(plan.training_skill) +
      ' 技能 → 专精 ' + Number(plan.training_level || 1) + '（训练倒计时结束后再次执行即可确认达标）</div>'
    : '';
  var lv7Note = plan.skill_level_7_verified
    ? '普通技能 7 级已确认（训练室繁忙时支持 0 秒快速跳过）'
    : (plan.auto_skill_level_7 !== false ? '未满 7 级时自动补升普通技能 7 级' : '仅执行专精');
  var predHtml = '';
  if (!plan.completed && plan.enabled !== false) {
    var pred = cultivationPredictMasteryMaterials(plan.operator_id, targets, current, sharedPool);
    predHtml = renderCultivationMasteryPredictionBox(pred);
  }
  var busyAttr = state.masteryBusyId ? ' disabled' : '';
  var topDisabled = (busyAttr || index === 0) ? ' disabled' : '';
  var upDisabled = (busyAttr || index === 0) ? ' disabled' : '';
  var downDisabled = (busyAttr || index >= total - 1) ? ' disabled' : '';
  var actions = '<button type="button" class="btn btn-sm btn-s" title="置顶最高优先级" onclick="setCultivationMasteryPlanState(\'' + esc(plan.id) + '\', {move:\'top\'})"' + topDisabled + '>置顶</button>' +
    '<button type="button" class="btn btn-sm btn-s" title="上移一位" onclick="setCultivationMasteryPlanState(\'' + esc(plan.id) + '\', {move:\'up\'})"' + upDisabled + '>上移</button>' +
    '<button type="button" class="btn btn-sm btn-s" title="下移一位" onclick="setCultivationMasteryPlanState(\'' + esc(plan.id) + '\', {move:\'down\'})"' + downDisabled + '>下移</button>' +
    '<button type="button" class="btn btn-sm btn-s" onclick="cultivationEditMasteryPlan(\'' + esc(plan.id) + '\')"' + busyAttr + '>编辑</button>';
  if (!plan.completed) {
    actions += plan.enabled === false
      ? '<button type="button" class="btn btn-sm btn-s" onclick="setCultivationMasteryPlanState(\'' + esc(plan.id) + '\', {enabled:true})"' + busyAttr + '>恢复</button>'
      : '<button type="button" class="btn btn-sm btn-s" onclick="setCultivationMasteryPlanState(\'' + esc(plan.id) + '\', {enabled:false})"' + busyAttr + '>暂停</button>';
    actions += '<button type="button" class="btn btn-sm btn-s" onclick="setCultivationMasteryPlanState(\'' + esc(plan.id) + '\', {completed:true})"' + busyAttr + '>完成</button>';
  }
  actions += '<button type="button" class="btn btn-sm btn-s" onclick="setCultivationMasteryPlanState(\'' + esc(plan.id) + '\', {delete:true})"' + busyAttr + '>删除</button>';

  return '<div class="cult-goal' + (plan.completed ? ' is-completed' : '') + '">' +
    '<div class="cult-goal-head"><div style="width:100%">' +
      '<div class="cult-pick-head">' +
        cultivationAvatarHtml(plan.operator_id, name) +
        '<div><div class="cult-goal-name">' + (index + 1) + '. ' + esc(name) +
          '<span class="' + tagClass + '">' + esc(statusLabel) + '</span></div>' +
        '<div class="cult-goal-meta">目标专精：' + esc(targetParts.join(' · ') || '无') +
          ' · 已确认进度：' + esc(currentParts.join(' · ') || '待首次执行') + '</div>' +
        '<div class="cult-goal-meta">策略：' + esc(lv7Note) +
          (plan.last_run_at ? ' · 最近执行：' + esc(cultivationFormatTime(plan.last_run_at)) : '') + '</div></div>' +
      '</div>' +
      waitEliteLine +
      trainingLine +
      predHtml +
    '</div></div>' +
    '<div class="cult-goal-actions">' + actions + '</div>' +
  '</div>';
}

var CULTIVATION_FAST_CIRCUIT_LABELS = {
  busy_reschedule_cap: '训练室繁忙重试已达上限，顺延至下次常规日常',
  daily_wake_cap: '24 小时独立唤醒次数已达上限，顺延至下次常规日常',
  startup_failed: '启动自检未通过，已熔断保护，待下次常规日常恢复',
  server_maintenance: '检测到服务器维护，已暂停唤醒，待下次常规日常恢复',
  run_error: '上次独立唤醒执行异常，已熔断保护，待下次常规日常恢复',
};

var CULTIVATION_FAST_NEXT_MAT_LABELS = {
  ready: '下阶材料现成充足',
  craftable: '下阶材料加工站可合成',
  unknown: '仓库快照待复核（允许按计划唤醒）',
  insufficient: '下阶材料不足（已自动停表，待常规日常刷齐）',
  none: '当前为最后一步（交由常规日常顺带收尾）',
};

function cultivationMasteryFastStatusMeta(fs, mastery) {
  var st = String((fs && fs.status) || 'disabled');
  var coalescedTime = cultivationFormatTimeHHMM(fs && fs.coalesced_into_at);
  if (st === 'armed') {
    return {label: '待唤醒', badgeCls: 'primary', shortCode: 'ARMED'};
  }
  if (st === 'coalesced') {
    var mergeLabel = coalescedTime
      ? ('已合并至 ' + coalescedTime + ' 常规任务')
      : (fs.coalesced_into_label ? ('已合并至 ' + fs.coalesced_into_label) : '已合并至常规任务');
    return {label: mergeLabel, badgeCls: 'ok', shortCode: 'MERGED'};
  }
  if (st === 'running') {
    return {label: '唤醒执行中', badgeCls: 'primary', shortCode: 'RUNNING'};
  }
  if (st === 'lock_deferred') {
    return {label: '锁忙顺延', badgeCls: 'warn', shortCode: 'DEFERRED'};
  }
  if (st === 'circuit_open') {
    return {label: '熔断保护中', badgeCls: 'err', shortCode: 'TRIPPED'};
  }
  if (st === 'skipped') {
    return {label: '已跳过本次唤醒', badgeCls: 'warn', shortCode: 'SKIPPED'};
  }
  if (st === 'completed' || st === 'idle') {
    return {label: '已完成或停表', badgeCls: '', shortCode: 'IDLE'};
  }
  if (fs && fs.enabled && mastery && !mastery.enabled) {
    return {label: '需先开启自动专精', badgeCls: 'warn', shortCode: 'GATED'};
  }
  return {label: '未启用', badgeCls: '', shortCode: 'OFF'};
}

function cultivationMasteryFastTimeSourceMeta(fs) {
  var src = String((fs && fs.time_source) || 'none');
  if (src === 'ocr') return {label: '实测倒计时', tagCls: 'is-ready'};
  if (src === 'formula') return {label: '公式估算', tagCls: 'is-warn'};
  return {label: '暂无计时', tagCls: ''};
}

function renderCultivationMasteryFastPanel(mastery) {
  var state = cultivationState();
  var fs = cultivationMasteryFastSchedule();
  var statusMeta = cultivationMasteryFastStatusMeta(fs, mastery);
  var srcMeta = cultivationMasteryFastTimeSourceMeta(fs);
  var activeTraining = (mastery.plans || []).find(function(p) {
    return p && !p.completed && p.enabled !== false && (p.status === 'training' || Number(p.training_skill) > 0);
  }) || null;

  var opId = fs.operator_id || (activeTraining ? String(activeTraining.operator_id || '') : '');
  var opName = fs.operator_name || (opId ? cultivationOperatorName(opId, activeTraining) : '');
  var skillIndex = fs.skill_index || (activeTraining ? Number(activeTraining.training_skill) || 0 : 0);
  var targetLevel = fs.target_level || (activeTraining ? Number(activeTraining.training_level) || 0 : 0);

  var targetHeadline = opName
    ? (esc(opName) + (skillIndex > 0 ? (' · ' + skillIndex + '技能') : '') +
      (targetLevel > 0 ? (' ' + cultivationMasterySkillLabel(targetLevel)) : ''))
    : '暂无进行中专精训练';

  var trainerBits = [];
  if (fs.trainer_name) {
    var bonusSuffix = (typeof fs.trainer_bonus_pct === 'number' && isFinite(fs.trainer_bonus_pct))
      ? ('（+' + fs.trainer_bonus_pct + '%）')
      : '';
    trainerBits.push('协助者：' + fs.trainer_name + bonusSuffix);
  }
  if (fs.time_source_detail) trainerBits.push(fs.time_source_detail);
  var targetSub = trainerBits.length
    ? trainerBits.join(' · ')
    : (fs.time_source === 'ocr'
      ? '来自 Infrast(Training) 实测识别'
      : (fs.time_source === 'formula'
        ? '按预期 Top-1 精二协助者真实速度折算'
        : '待下次专精执行或重新排期后更新'));

  var finishTimeStr = cultivationFormatTime(fs.estimated_finish_at);
  var finishMain = finishTimeStr ? ('<span class="mono">' + esc(finishTimeStr) + '</span>') : '—';
  var finishSub = fs.estimated_finish_at
    ? ('<span class="mono cult-fast-countdown" data-fast-countdown="finish" data-target-iso="' +
        esc(fs.estimated_finish_at) + '">' +
        esc(cultivationFormatCountdown(fs.estimated_finish_at, 'finish')) + '</span>')
    : '当前无训练倒计时';
  var probeNote = fs.last_probe_at
    ? ('<div class="cult-fast-micro">最近校准 <span class="mono">' + esc(cultivationFormatTimeShort(fs.last_probe_at)) + '</span></div>')
    : '';

  var wakeMain = '—';
  var wakeSub = '';
  var wakeTargetIso = fs.status === 'lock_deferred'
    ? (fs.deferred_until || fs.next_wake_at)
    : fs.next_wake_at;
  if (fs.status === 'armed' && wakeTargetIso) {
    wakeMain = '<span class="mono">' + esc(cultivationFormatTime(wakeTargetIso)) + '</span>';
    wakeSub = '<span class="mono cult-fast-countdown" data-fast-countdown="wake" data-target-iso="' +
      esc(wakeTargetIso) + '">' + esc(cultivationFormatCountdown(wakeTargetIso, 'wake')) +
      '</span> · 含 +' + fs.buffer_minutes + ' 分钟缓冲';
  } else if (fs.status === 'lock_deferred') {
    wakeMain = wakeTargetIso
      ? ('<span class="mono txt-warn">' + esc(cultivationFormatTime(wakeTargetIso)) + '</span>')
      : '<span class="txt-warn">锁忙顺延中</span>';
    wakeSub = (wakeTargetIso
      ? ('<span class="mono cult-fast-countdown" data-fast-countdown="wake" data-target-iso="' +
          esc(wakeTargetIso) + '">' + esc(cultivationFormatCountdown(wakeTargetIso, 'wake')) + '</span> · ')
      : '') + '主任务锁忙，重试 ' + fs.retry_count + '/' + fs.max_retries;
  } else if (fs.status === 'coalesced') {
    var coalesceAtStr = cultivationFormatTime(fs.coalesced_into_at);
    var coalesceTitle = fs.coalesced_into_label ||
      (cultivationFormatTimeHHMM(fs.coalesced_into_at) ? (cultivationFormatTimeHHMM(fs.coalesced_into_at) + ' 常规日常') : '下次常规任务');
    wakeMain = '<span class="txt-ok">' + esc(coalesceTitle) + '</span>';
    wakeSub = (coalesceAtStr ? ('<span class="mono">' + esc(coalesceAtStr) + '</span> · ') : '') +
      '距常规任务不足 ' + fs.coalesce_minutes + ' 分钟，已自动合并';
  } else if (fs.status === 'running') {
    var arrow = typeof svgIcon === 'function' ? (' ' + svgIcon('arrow', 'icon icon-xs') + ' ') : ' / ';
    wakeMain = '<span class="txt-craft">独立唤醒执行中</span>';
    wakeSub = 'StartUp' + arrow + 'OperProgress' + arrow + 'Depot';
  } else if (fs.status === 'circuit_open') {
    wakeMain = '<span class="txt-lack">熔断保护中</span>';
    var circuitText = CULTIVATION_FAST_CIRCUIT_LABELS[fs.circuit_reason] || fs.reason || '已触发保护，待下次常规日常自动恢复';
    wakeSub = esc(circuitText) +
      (fs.circuit_open_until ? ('（至 <span class="mono">' + esc(cultivationFormatTimeShort(fs.circuit_open_until)) + '</span>）') : '');
  } else if (fs.status === 'skipped') {
    wakeMain = '<span class="txt-warn">已跳过本次唤醒</span>';
    wakeSub = esc(fs.reason || '本次训练不单独唤醒，可随时恢复排期或等待下次常规日常');
  } else if (fs.status === 'disabled') {
    if (fs.enabled && !mastery.enabled) {
      wakeMain = '<span class="txt-warn">需先开启自动专精</span>';
      wakeSub = esc(fs.reason || '请先开启上方「自动推进开关」，快速专精排期即刻生效');
    } else {
      wakeMain = '未启用';
      wakeSub = '开启「快速专精自动续训」后自动接管训练完工唤醒';
    }
  } else {
    wakeMain = '已完成或停表';
    var idleReason = fs.reason || CULTIVATION_FAST_NEXT_MAT_LABELS[fs.next_step_material_state] || '当前无待唤醒专精步骤';
    wakeSub = esc(idleReason);
  }

  var quotaCls = fs.wakes_24h >= fs.max_wakes_24h
    ? 'txt-lack'
    : (fs.wakes_24h >= Math.max(1, fs.max_wakes_24h - 1) ? 'txt-warn' : '');
  var busyMeta = fs.busy_reschedules > 0
    ? (' · 繁忙顺延 <span class="mono">' + fs.busy_reschedules + '/' + fs.max_busy_reschedules + '</span>')
    : '';
  var nextStepMeta = '';
  if (fs.next_step_label) {
    nextStepMeta = '下阶：' + fs.next_step_label +
      (CULTIVATION_FAST_NEXT_MAT_LABELS[fs.next_step_material_state]
        ? ('（' + CULTIVATION_FAST_NEXT_MAT_LABELS[fs.next_step_material_state] + '）')
        : '');
  } else if (fs.next_step_material_state && fs.next_step_material_state !== 'none') {
    nextStepMeta = CULTIVATION_FAST_NEXT_MAT_LABELS[fs.next_step_material_state] || '';
  }

  var busyBtn = (state.masterySaving || !!state.masteryBusyId) ? ' disabled' : '';
  var canCancel = fs.enabled && mastery.enabled && (fs.status === 'armed' || fs.status === 'lock_deferred');
  var canReplan = fs.enabled && mastery.enabled;
  var replanLabel = fs.status === 'circuit_open'
    ? '重置熔断并重排'
    : (fs.status === 'skipped' ? '恢复本次排期' : '立即重新排期');

  var clockSvg = typeof svgIcon === 'function' ? svgIcon('clock', 'icon icon-sm') : '';
  var refreshSvg = typeof svgIcon === 'function' ? svgIcon('refresh', 'icon icon-xs') : '';
  var shieldSvg = typeof svgIcon === 'function' ? svgIcon('shield', 'icon icon-xs') : '';
  var reasonBanner = (fs.reason && fs.status !== 'circuit_open' && fs.status !== 'idle' && fs.status !== 'completed' && fs.status !== 'disabled')
    ? ('<div class="cult-fast-reason">' + esc(fs.reason) + '</div>')
    : '';

  return '<div class="cult-subpane cult-fast-strip" id="cultMasteryFastStrip">' +
    '<div class="cult-fast-head">' +
      '<div class="cult-fast-title-group">' +
        '<span class="cult-fast-title">' + clockSvg + '<span>快速专精调度状态</span></span>' +
        '<span class="cult-fast-rules">&lt; <span class="mono">' + fs.coalesce_minutes + '</span> 分钟自动合并常规日常 · 全天候 · 独立调度锁</span>' +
      '</div>' +
      '<span class="badge ' + statusMeta.badgeCls + '" id="cultMasteryFastStatusBadge">' + esc(statusMeta.label) + '</span>' +
    '</div>' +
    '<div class="cult-fast-grid">' +
      '<div class="cult-fast-cell">' +
        '<div class="cult-fast-label">当前训练与计时来源</div>' +
        '<div class="cult-fast-value">' + targetHeadline +
          '<span class="cult-tag ' + srcMeta.tagCls + '" id="cultMasteryFastSourceBadge">' + esc(srcMeta.label) + '</span>' +
          (fs.reducetime_chain_active && fs.status !== 'disabled' && fs.status !== 'completed' && (opName || fs.step_key)
            ? '<span class="cult-tag is-craft" id="cultMasteryFastReducetimeBadge">连训减半 -50%</span>'
            : '') +
        '</div>' +
        '<div class="cult-fast-sub">' + esc(targetSub) + '</div>' +
      '</div>' +
      '<div class="cult-fast-cell">' +
        '<div class="cult-fast-label">预计完工时间（北京时间）</div>' +
        '<div class="cult-fast-value">' + finishMain + '</div>' +
        '<div class="cult-fast-sub">' + finishSub + '</div>' +
        probeNote +
      '</div>' +
      '<div class="cult-fast-cell">' +
        '<div class="cult-fast-label">下次唤醒排期</div>' +
        '<div class="cult-fast-value">' + wakeMain + '</div>' +
        '<div class="cult-fast-sub">' + wakeSub + '</div>' +
      '</div>' +
      '<div class="cult-fast-cell">' +
        '<div class="cult-fast-label">24h 独立唤醒配额与操作</div>' +
        '<div class="cult-fast-value">' +
          '<span class="mono ' + quotaCls + '" id="cultMasteryFastQuota">' + fs.wakes_24h + ' / ' + fs.max_wakes_24h + '</span>' +
          '<span class="cult-fast-quota-note">次 / 24h' + busyMeta + '</span>' +
        '</div>' +
        (nextStepMeta ? ('<div class="cult-fast-sub">' + esc(nextStepMeta) + '</div>') : '') +
        '<div class="cult-fast-actions">' +
          (canCancel
            ? ('<button type="button" class="btn btn-sm btn-s" id="cultMasteryFastCancelBtn" onclick="runCultivationMasteryScheduleAction(\'cancel\')"' +
                busyBtn + '>跳过本次唤醒</button>')
            : '') +
          (fs.enabled
            ? ('<button type="button" class="btn btn-sm btn-s" id="cultMasteryFastReplanBtn" onclick="runCultivationMasteryScheduleAction(\'replan\')"' +
                ((!canReplan || busyBtn) ? ' disabled' : '') + '>' +
                (fs.status === 'circuit_open' ? shieldSvg : refreshSvg) + esc(replanLabel) + '</button>')
            : '') +
        '</div>' +
      '</div>' +
    '</div>' +
    reasonBanner +
    '<details class="cult-fast-details">' +
      '<summary>协助者自动选择策略与公式估算依据说明</summary>' +
      '<div class="cult-fast-details-body">' +
        '<p><b>上游协助者选择策略（MaaCore v6.23.3 实测）：</b>执行专精时先确认开启训练再切换协助者，使已驻守满 5 小时的艾丽妮 / 逻各斯在专一升专二、专二升专三连训时可自然触发 -50% 减时；专一与专二阶段优先给具备时间缩减加成的协助者计 +0.7 权重（同职业总分 1.0），专三阶段自动改选最高加速协助者（如 +95% / +70% 专三专精干员）；心情低于 16/24 的干员自动排除。</p>' +
        '<p><b>实测倒计时与公式估算回退：</b>每次专精执行后优先通过隔离的 Infrast(Training) 探针识别获取「实测倒计时」并加 +' + fs.buffer_minutes + ' 分钟缓冲；若探针暂未读到倒计时，自动回退「公式估算」——按预期 Top-1 精二协助者真实速度折算基础耗时（专一 8h / 专二 16h / 专三 24h），并在完整追踪到同干员上一阶使用艾丽妮 / 逻各斯连续满 5 小时衔接专二或专三时自动启用 -50% 减半链感知（无先前追踪记录时不盲猜减半）；若因心情低于 16/24 或人工更换协助者导致偶发早醒，由 TrainingRoomBusy 探针自动取消减半假设并重排。</p>' +
        '<p><b>防冲突与熔断保护：</b>由独立定时调度器按专属调度锁运行（与主任务锁解耦），全天候生效；距常规日常或基建排班不足 ' + fs.coalesce_minutes + ' 分钟及更新窗口自动合并，不单独冷启动；锁忙按 +10 分钟最多顺延 ' + fs.max_retries + ' 次；触发 24h 上限（' + fs.max_wakes_24h + ' 次）、繁忙顺延超限、启动异常或维护时自动熔断并待下次常规日常恢复。</p>' +
      '</div>' +
    '</details>' +
  '</div>';
}

function renderCultivationMasteryWindow() {
  var state = cultivationState();
  var mastery = cultivationMastery();
  var fastSched = cultivationMasteryFastSchedule();
  var mRuntime = mastery.runtime || {};
  var mStatusLabel = CULTIVATION_MASTERY_RUNTIME_LABELS[mRuntime.status] || (mRuntime.status || '空闲');
  var mRuntimeLine = '专精运行状态：' + mStatusLabel +
    (mRuntime.message ? ' · ' + mRuntime.message : '') +
    (mRuntime.updated_at ? ' · 更新于 ' + cultivationFormatTime(mRuntime.updated_at) : '');
  var candidates = cultivationMasteryOperatorCandidates();
  var sharedPool = cultivationFreshInventoryPool();
  var planRows = mastery.plans.map(function(plan, index) {
    return renderCultivationMasteryPlanRow(plan, index, sharedPool, mastery.plans.length);
  }).join('');
  var autoSortBtn = mastery.plans.length > 1
    ? '<button type="button" class="btn btn-sm btn-s" onclick="setCultivationMasteryPlanState(\'\', {move:\'auto\'})"' +
      (state.masteryBusyId ? ' disabled' : '') + '>按专精状态排序（专精中置顶）</button>'
    : '';
  var fastRuleHint = '< ' + fastSched.coalesce_minutes + ' 分钟自动合并常规日常 · 全天候 · 独立调度锁';

  return '<section class="card" id="cultMasteryWindow">' +
    '<div class="section-title">技能专精升级（独立小窗口 · 与干员培养异步）</div>' +
    '<div class="cult-toolbar">' +
      '<div class="cult-field"><label>自动推进开关</label>' +
        '<label class="cult-switch"><input type="checkbox" id="cultMasteryEnabled" ' +
        (mastery.enabled ? 'checked' : '') +
        (state.masterySaving ? ' disabled' : '') +
        ' onchange="saveCultivationMasterySettings(this.checked)">' +
        '<span>随日常任务收尾自动推进技能专精（与干员精英/等级培养完全异步，不接管日常理智刷图）</span></label></div>' +
      '<div class="cult-field"><label>快速专精自动续训</label>' +
        '<label class="cult-switch"><input type="checkbox" id="cultMasteryFastEnabled" ' +
        (fastSched.enabled ? 'checked' : '') +
        (state.masterySaving ? ' disabled' : '') +
        ' onchange="saveCultivationMasteryFastSettings(this.checked)">' +
        '<span>快速专精自动续训（' + esc(fastRuleHint) + '）</span></label></div>' +
      '<div class="cult-field"><label>专精操作</label><div class="cult-actions">' +
        '<button type="button" class="btn btn-sm btn-s" id="cultMasteryAddBtn" onclick="cultivationOpenMasteryDraft(\'\')">+ 添加专精计划</button>' +
        '<button type="button" class="btn btn-sm btn-p" id="cultMasteryRunBtn" onclick="startCultivationMasteryRun()" ' +
        (state.runPending ? 'disabled' : '') + '>立即执行专精</button>' +
      '</div>' +
      '<div class="cult-note">支持训练室 1~3 技能专精一至三，缺高阶材料时自动赴加工站递归合成下位材料。</div></div>' +
    '</div>' +
    '<div class="cult-note" style="margin-top:10px">' + esc(mRuntimeLine) + '</div>' +
    (state.masteryError ? '<div class="cult-error">' + esc(state.masteryError) + '</div>' : '') +
    (state.masteryNotice ? '<div class="cult-result">' + esc(state.masteryNotice) + '</div>' : '') +
    renderCultivationMasteryFastPanel(mastery) +
    '<div class="cult-subpane">' +
      '<div class="cult-section-title">干员头像快速选择（专精中与队列干员自动置顶 · 点击头像配置专精并预测库存）</div>' +
      renderCultivationMasteryFilterBar() +
      '<div id="cultMasteryPickerMount">' + renderCultivationMasteryAvatarGrid(candidates) + '</div>' +
    '</div>' +
    '<div id="cultMasteryDraftMount">' +
      (state.masteryDraft ? renderCultivationMasteryDraftForm(state.masteryDraft, candidates) : '') +
    '</div>' +
    '<div class="cult-subpane"><div class="cult-section-title" style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">' +
      '<span>专精计划队列（专精中默认优先 · 支持自由置顶/上下排序 · 自动结合仓库库存预测缺口）</span>' +
      autoSortBtn +
    '</div>' +
      (planRows || '<div class="cult-empty">还没有技能专精计划，点击上方任意干员头像或“+ 添加专精计划”即可配置。</div>') +
    '</div>' +
  '</section>';
}

// ─── Autonomous SideStory Clear & Net-Stock 4000-Sanity Agent Window ───

function activityAgentPayload() {
  var raw = cultivationData().activity_agent;
  return (raw && typeof raw === 'object') ? raw : null;
}

function activityAgentCurrentDraft() {
  var state = cultivationState();
  var payload = activityAgentPayload() || {};
  var settings = payload.settings || {};
  var ev = payload.active_event || null;
  var actName = ev ? String(ev.name || '') : '';
  var kwMap = settings.entry_keywords || {};
  var serverKw = '';
  if (ev && typeof ev.user_entry_keyword === 'string') {
    serverKw = ev.user_entry_keyword;
  } else if (actName && Array.isArray(kwMap[actName])) {
    serverKw = kwMap[actName].join(' / ');
  }
  if (state.actAgentDraft && state.actAgentDirty) {
    return state.actAgentDraft;
  }
  return {
    enabled: !!settings.enabled,
    auto_clear: settings.auto_clear !== false,
    target_sanity: String(settings.target_sanity != null ? settings.target_sanity : 4000),
    entry_keyword: serverKw,
  };
}

function activityAgentSetDraft(patch) {
  var state = cultivationState();
  var base = activityAgentCurrentDraft();
  state.actAgentDraft = Object.assign({}, base, patch || {});
  state.actAgentDirty = true;
  state.actAgentError = '';
  if (!patch || (!Object.prototype.hasOwnProperty.call(patch, 'target_sanity') &&
      !Object.prototype.hasOwnProperty.call(patch, 'entry_keyword'))) {
    cultivationRenderIfVisible();
  } else {
    var dirtyEl = (typeof document !== 'undefined' && typeof document.getElementById === 'function')
      ? document.getElementById('actAgentDirtyBadge')
      : null;
    if (dirtyEl) dirtyEl.style.display = 'inline-block';
  }
  return state.actAgentDraft;
}

async function runActivityAgentQuickAction(actionPatch) {
  var state = cultivationState();
  if (state.actAgentSaving) return false;
  var payload = activityAgentPayload();
  if (!payload || !actionPatch) return false;
  var body = {revision: payload.revision};
  if (actionPatch.mark_all_cleared) body.mark_all_cleared = true;
  if (actionPatch.reset_failures) body.reset_failures = true;
  state.actAgentSaving = true;
  state.actAgentError = '';
  state.actAgentNotice = '';
  state.fetchSeq += 1;
  cultivationRenderIfVisible();
  try {
    var response = await apiResponse('activity-agent/settings', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body),
    });
    if (!response.ok || !response.data || response.data.ok === false) {
      state.actAgentError = cultivationErrorText(response.data) || '活动代理操作失败';
      return false;
    }
    var readData = await cultivationReadBack();
    if (readData) {
      applyCultivationPayload(readData, {preserveDraft: true, keepMessages: true});
    } else if (state.data) {
      state.data.activity_agent = response.data;
    }
    state.actAgentNotice = actionPatch.mark_all_cleared
      ? '已将本期活动全部关卡标记为已首通'
      : '已重置本期活动关卡熔断计数';
    return true;
  } finally {
    state.actAgentSaving = false;
    cultivationRenderIfVisible();
  }
}

async function saveActivityAgentSettings(extraPatch) {
  if (extraPatch && (extraPatch.mark_all_cleared || extraPatch.reset_failures)) {
    return runActivityAgentQuickAction(extraPatch);
  }
  var state = cultivationState();
  if (state.actAgentSaving) return false;
  var payload = activityAgentPayload();
  if (!payload) return false;
  var draft = Object.assign({}, activityAgentCurrentDraft(), extraPatch || {});
  var rawSanity = String(draft.target_sanity || '').trim();
  if (!/^[0-9]+$/.test(rawSanity)) {
    state.actAgentError = '搬店理智目标必须为 100~50000 的整数';
    cultivationRenderIfVisible();
    return false;
  }
  var numSanity = parseInt(rawSanity, 10);
  if (!Number.isInteger(numSanity) || numSanity < 100 || numSanity > 50000) {
    state.actAgentError = '搬店理智目标必须为 100~50000 的整数';
    cultivationRenderIfVisible();
    return false;
  }
  var body = {
    enabled: !!draft.enabled,
    auto_clear: !!draft.auto_clear,
    target_sanity: numSanity,
    revision: payload.revision,
  };
  var ev = payload.active_event || null;
  if (ev && ev.name) {
    body.entry_activity_name = String(ev.name);
    body.entry_keyword = String(draft.entry_keyword || '').trim();
  }
  if (extraPatch && extraPatch.mark_all_cleared) body.mark_all_cleared = true;
  if (extraPatch && extraPatch.reset_failures) body.reset_failures = true;

  state.actAgentSaving = true;
  state.actAgentError = '';
  state.actAgentNotice = '';
  state.fetchSeq += 1;
  cultivationRenderIfVisible();
  try {
    var response = await apiResponse('activity-agent/settings', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body),
    });
    if (!response.ok || !response.data || response.data.ok === false) {
      state.actAgentError = cultivationErrorText(response.data) || '活动代理设置保存失败';
      return false;
    }
    state.actAgentDirty = false;
    state.actAgentDraft = null;
    var readData = await cultivationReadBack();
    if (readData) {
      applyCultivationPayload(readData, {preserveDraft: true, keepMessages: true});
    } else if (state.data) {
      state.data.activity_agent = response.data;
    }
    state.actAgentNotice = (extraPatch && extraPatch.mark_all_cleared)
      ? '已将本期活动全部关卡标记为已首通'
      : ((extraPatch && extraPatch.reset_failures) ? '已重置本期活动关卡熔断计数' : '活动自动代理设置已保存');
    return true;
  } finally {
    state.actAgentSaving = false;
    cultivationRenderIfVisible();
  }
}

async function startActivityAgentRun(allowMedicine) {
  var state = cultivationState();
  if (state.runPending) return false;
  if (allowMedicine && typeof confirm === 'function') {
    if (!confirm('确认允许消耗库存理智药，一次性推完本期新活动剩余首通关卡并开始刷低库存材料吗？')) {
      return false;
    }
  }
  state.runPending = true;
  state.actAgentError = '';
  state.actAgentNotice = '';
  state.fetchSeq += 1;
  cultivationRenderIfVisible();
  try {
    var response = await apiResponse('activity-agent/run', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({allow_medicine: !!allowMedicine}),
    });
    if (!response.ok || !response.data || response.data.ok === false) {
      state.actAgentError = cultivationErrorText(response.data) || '活动代理任务未能启动';
      return false;
    }
    state.actAgentNotice = allowMedicine
      ? '已启动活动吃药速通与低库存刷取任务（可在日志页查看实时输出）'
      : '已启动活动自动开荒与低库存刷取任务（仅消耗自然理智）';
    await loadCultivation({preserveDraft: true});
    return true;
  } finally {
    state.runPending = false;
    cultivationRenderIfVisible();
  }
}

function renderActivityAgentWindow() {
  var payload = activityAgentPayload();
  if (!payload) return '';
  var state = cultivationState();
  var draft = activityAgentCurrentDraft();
  var ev = payload.active_event || null;
  var dec = payload.decision || {};
  var rt = payload.runtime || {};
  var rtLine = '代理状态：' + (rt.status || 'idle') +
    (rt.message ? ' · ' + rt.message : '') +
    (rt.updated_at ? ' · ' + cultivationFormatTime(rt.updated_at) : '');

  var eventHtml = '';
  if (!ev) {
    eventHtml = '<div class="cult-empty" style="margin-top:12px">当前没有开放中的 SideStory 活动；新活动开服并更新资源后将自动发现并接管。</div>';
  } else {
    var spent = Number(ev.spent_sanity) || 0;
    var target = Math.max(1, Number(ev.target_sanity) || 4000);
    var pct = Math.min(100, Math.round((spent / target) * 100));
    var remDays = Math.floor((Number(ev.remaining_seconds) || 0) / 86400);
    var remHours = Math.floor(((Number(ev.remaining_seconds) || 0) % 86400) / 3600);
    var cp = ev.clear_progress || {cleared_count: 0, total_count: 0, stages: []};
    var manualStages = Array.isArray(cp.manual_clear_stages) ? cp.manual_clear_stages : [];
    var hasFailures = (cp.stages || []).some(function(s) {
      return Number(s.failures) > 0 || Number(s.failed_day_count) > 0 || !!s.manual_clear_required;
    }) || (ev.failed_copilot_ids || []).length > 0;

    var candsHtml = '<div class="cult-activity-grid">' +
      (ev.candidates || []).map(function(c) {
        var isPicked = dec.selected_stage === c.stage && !ev.shop_budget_met;
        var cardCls = 'cult-mat-item ' + (isPicked ? 'is-craft' : (c.blocked ? 'is-lack' : 'is-ok'));
        var tagHtml = isPicked
          ? '<span class="cult-mat-badge is-craft">当前锁定</span>'
          : (c.manual_clear_required ? '<span class="cult-mat-badge is-lack">待人工通关</span>'
            : (c.blocked ? '<span class="cult-mat-badge is-lack">已熔断</span>'
              : (c.cleared ? '<span class="cult-mat-badge is-ok">已解锁代理</span>'
                : (c.assumed_unlocked ? '<span class="cult-mat-badge is-ok">复刻默认解锁</span>'
                  : (c.deferred_today ? '<span class="cult-mat-badge">明日重试</span>'
                    : '<span class="cult-mat-badge">待首通</span>')))));
        return '<div class="' + cardCls + '">' +
          '<div class="cult-mat-item-head">' +
            '<span><b class="mono">' + esc(c.stage) + '</b> · ' + esc(c.item_name) + '<span class="cult-ap-cost">（' + Number(c.ap_cost || 21) + ' 理智）</span></span>' +
            tagHtml +
          '</div>' +
          '<div class="cult-mat-item-sub">仓库现成 <b class="mono">' + Number(c.depot_stock || 0) + '</b> − 培养/专精需求 <b class="mono">' +
            Number(c.active_demand || 0) + '</b> ＝ <b class="mono">净库存 ' + Number(c.net_stock || 0) + '</b></div>' +
        '</div>';
      }).join('') + '</div>';

    var stagesPills = (cp.stages || []).map(function(st) {
      if (st.cleared) {
        return '<span class="pip is-done">' + esc(st.code) + '</span>';
      }
      if (st.manual_clear_required) {
        return '<span class="pip is-lack" title="' + esc(st.fail_reason || '连续2天自动未通') + '">' + esc(st.code) + '（待人工通关）</span>';
      }
      if (st.blocked && st.blocked_by) {
        return '<span class="pip is-lack">' + esc(st.code) + '（前置待手动）</span>';
      }
      if (st.blocked) {
        return '<span class="pip is-lack">' + esc(st.code) + '（熔断）</span>';
      }
      if (st.deferred_today && st.blocked_by) {
        return '<span class="pip">' + esc(st.code) + '（顺延次日）</span>';
      }
      if (st.deferred_today) {
        return '<span class="pip" title="' + esc(st.fail_reason || '今日已尝试失败') + '">' + esc(st.code) + '（1/2天·明日重试）</span>';
      }
      return '<span class="pip is-next">' + esc(st.code) + '</span>';
    }).join(' ');

    var manualBanner = manualStages.length > 0
      ? '<div class="cult-error" style="margin-top:10px">关卡 ' + esc(manualStages.join('、')) +
        ' 已连续 2 个游戏日自动首通失败，后续已停止自动尝试并发送 TG 通知；请手动借助战通关，完成后可点击下方「全部标为已首通」。</div>'
      : '';

    var setLine = ev.selected_set_title
      ? ' · 已匹配零助战作业集：<b>' + esc(ev.selected_set_title) + '</b>'
      : ' · 开荒时自动检索 PRTS「一摆到底」100% 自持干员作业（0 助战）';

    eventHtml = '<div class="cult-subpane">' +
      '<div class="cult-section-title" style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px">' +
        '<span>当期活动：' + esc(ev.name) + '（<span class="mono">' + esc(ev.prefix) + '</span> · <span class="mono">' + esc(ev.activity_id) + '</span>）</span>' +
        '<span class="cult-tag ' + (ev.shop_budget_met ? 'is-ready' : 'is-craft') + '">' +
          (ev.shop_budget_met ? '搬店理智已达标' : ('剩余 ' + remDays + '天' + remHours + '小时')) +
        '</span>' +
      '</div>' +
      '<div class="cult-note">' + esc(dec.reason || '') + '</div>' +
      manualBanner +
      '<div style="margin-top:12px">' +
        '<div class="meter-head">' +
          '<span>搬空商店理智进度</span>' +
          '<strong class="mono">' + spent + ' / ' + target + ' 理智（' + pct + '%） · ' +
            (ev.shop_budget_met ? '后续理智已回流培养/常驻' : ('距目标还差 ' + Math.max(0, target - spent) + ' 理智')) + '</strong>' +
        '</div>' +
        '<div class="meter-track"><div class="meter-fill" style="width:' + pct + '%"></div></div>' +
      '</div>' +
      candsHtml +
      '<div class="cult-step-bar" style="margin-top:12px">' +
        '<span class="cult-step-label">首通开荒进度（' + Number(cp.cleared_count || 0) + '/' + Number(cp.total_count || 0) + '）：</span>' +
        '<div class="pip-strip" style="margin:0">' + stagesPills + '</div>' +
      '</div>' +
      '<div class="cult-note" style="margin-top:8px">来源：' + esc(ev.source || '') +
        (ev.has_official_stage_nav ? '（官方关卡导航已就绪）' : '（首日动态 OCR 导航已注入）') +
        setLine + '</div>' +
      '<div class="cult-actions" style="margin-top:12px">' +
        '<button type="button" class="btn btn-p" id="actAgentRunBtn" onclick="startActivityAgentRun(false)" ' +
          (state.runPending ? 'disabled' : '') + '>立即推进开荒/刷活动（仅自然理智）</button>' +
        '<button type="button" class="btn btn-s" id="actAgentRunMedBtn" onclick="startActivityAgentRun(true)" ' +
          (state.runPending ? 'disabled' : '') + '>允许吃药一键推完首通并开刷</button>' +
        (cp.cleared_count < cp.total_count
          ? '<button type="button" class="btn btn-s" onclick="saveActivityAgentSettings({mark_all_cleared:true})" ' +
              (state.actAgentSaving ? 'disabled' : '') + '>全部标为已首通</button>'
          : '') +
        (hasFailures
          ? '<button type="button" class="btn btn-s" onclick="saveActivityAgentSettings({reset_failures:true})" ' +
              (state.actAgentSaving ? 'disabled' : '') + '>重置关卡熔断</button>'
          : '') +
      '</div>' +
    '</div>';
  }

  return '<section class="card" id="cultActivityAgentWindow">' +
    '<div class="section-title">新活动自动开荒与低库存搬店代理（目标 C）</div>' +
    '<div class="cult-toolbar">' +
      '<div class="cult-field"><label>启用活动自动代理</label>' +
        '<label class="cult-switch"><input type="checkbox" id="actAgentEnabled" ' +
          (draft.enabled ? 'checked' : '') +
          ' onchange="activityAgentSetDraft({enabled:this.checked})">' +
        '<span>新活动开启后优先刷当期净库存最少（现成库存 − 培养/专精需求）的蓝材料关，刷满搬店理智后自动回流培养/常驻。</span></label></div>' +
      '<div class="cult-field"><label>新活动自动抄作业开荒</label>' +
        '<label class="cult-switch"><input type="checkbox" id="actAgentAutoClear" ' +
          (draft.auto_clear ? 'checked' : '') +
          ' onchange="activityAgentSetDraft({auto_clear:this.checked})">' +
        '<span>自动推完普通章全部关卡拿齐首通源石（禁用助战）；单关连续 2 个游戏日尝试失败则自动停试并发送 TG 人工通关提醒。</span></label></div>' +
      '<div class="cult-field"><label>搬店理智目标（每期活动）</label>' +
        '<input id="actAgentTargetSanity" type="text" inputmode="numeric" style="max-width:140px" value="' +
          esc(draft.target_sanity) + '" oninput="activityAgentSetDraft({target_sanity:this.value})">' +
        '<span class="cult-note">默认 4000 理智（约够搬空商店），达标后发 TG 提醒兑换商店。</span></div>' +
      (ev ? (
        '<div class="cult-field"><label>大厅关卡入口词（首日兜底）</label>' +
          '<input id="actAgentEntryKw" type="text" style="max-width:180px" placeholder="如：美梦时间" value="' +
            esc(draft.entry_keyword) + '" oninput="activityAgentSetDraft({entry_keyword:this.value})">' +
          '<span class="cult-note">官方未同步 &lt;前缀&gt;.json 时用此入口词进图。</span></div>'
      ) : '') +
      '<div class="cult-field"><label>保存</label><div class="cult-actions">' +
        '<button class="btn btn-p" id="actAgentSaveBtn" onclick="saveActivityAgentSettings()" ' +
          (state.actAgentSaving ? 'disabled' : '') + '>保存活动设置</button>' +
        '<span class="cult-tag" id="actAgentDirtyBadge" style="display:' + (state.actAgentDirty ? 'inline-block' : 'none') + '">未保存</span>' +
      '</div></div>' +
    '</div>' +
    '<div class="cult-note" style="margin-top:10px">' + esc(rtLine) + '</div>' +
    (payload.error ? '<div class="cult-error">' + esc(payload.error) + '</div>' : '') +
    (state.actAgentError ? '<div class="cult-error">' + esc(state.actAgentError) + '</div>' : '') +
    (state.actAgentNotice ? '<div class="cult-result">' + esc(state.actAgentNotice) + '</div>' : '') +
    eventHtml +
  '</section>';
}
