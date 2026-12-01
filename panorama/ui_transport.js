// Reassemble large server UI events. SPDX-License-Identifier: MIT
(function () {
  if (GameEvents.__ahbUiTransport && GameEvents.__ahbUiTransport.version === 2) return;
  GameEvents.__ahbUiTransport = { version: 2 };
  var subscribe = GameEvents.Subscribe;
  var unsubscribe = GameEvents.Unsubscribe;
  var listeners = Object.create(null);
  var pending = Object.create(null);
  var completed = Object.create(null);
  var pendingBytes = 0;
  var cache = Object.create(null);
  var cacheBytes = 0;
  var session = null;
  var readySent = false;
  var invalidReports = Object.create(null);
  var snapshots = {
    GetPlayerRelicData_feedback: true,
    GetPlayerSkillCoreData_feedback: true,
    GetPlayerWorldConnectorData_feedback: true,
    GetPlayerItemData_feedback: true,
    GetPlayerInfo_feedback: true,
    GetPlayerPrivilegeData_feedback: true,
    GetPlayerSevenDayLoginRecordsData_feedback: true,
    GetPlayerParticleList_feedback: true,
    GetPlayerParticleSetting_feedback: true,
    GetPlayerFavoriteArtifactList_feedback: true
  };

  function feedback(phase, frame, reason, count) {
    if (typeof GameEvents.SendCustomGameEventToServer !== 'function') return;
    var data = { phase: phase, version: 2 };
    if (frame && typeof frame.id === 'string' && /^u[0-9a-f]+_[0-9a-f]+$/.test(frame.id)) {
      data.id = frame.id;
      data.event = frame.event;
    }
    if (reason) data.reason = reason;
    if (count !== undefined) data.listeners = count;
    try { GameEvents.SendCustomGameEventToServer('ahb_ui_report', data); } catch (error) { /* Diagnostic only. */ }
  }

  function ready() {
    if (!readySent) { readySent = true; feedback('ready'); }
  }

  function removeCached(name) {
    if (!cache[name]) return;
    cacheBytes -= cache[name].bytes;
    delete cache[name];
  }

  function remember(record, text, now) {
    if (!snapshots[record.event]) return;
    var existing = cache[record.event];
    if (existing && existing.sequence > record.sequence) return;
    removeCached(record.event);
    Object.keys(cache).forEach(function (name) {
      if (now - cache[name].created > 120000) removeCached(name);
    });
    while (cacheBytes + record.size > 16777216 && Object.keys(cache).length) {
      var oldest = Object.keys(cache).sort(function (a, b) { return cache[a].created - cache[b].created; })[0];
      removeCached(oldest);
    }
    cache[record.event] = { text: text, bytes: record.size, created: now,
      id: record.id, event: record.event, sequence: record.sequence };
    cacheBytes += record.size;
  }

  GameEvents.Subscribe = function (name, callback) {
    var id = subscribe.call(GameEvents, name, callback);
    var listener = listeners[id] = { name: name, callback: callback, delivered: 0 };
    ready();
    var cached = cache[name];
    if (cached && Date.now() - cached.created <= 120000 && typeof $.Schedule === 'function') {
      // Defer until Subscribe has returned and the panel's mount has completed.
      $.Schedule(0, function () {
        if (listeners[id] !== listener || listener.delivered) return;
        try {
          listener.delivered += 1;
          callback(JSON.parse(cached.text));
          feedback('replayed', cached, null, 1);
        } catch (error) { report('callback', cached); }
      });
    }
    return id;
  };
  GameEvents.Unsubscribe = function (id) {
    delete listeners[id];
    return unsubscribe.call(GameEvents, id);
  };

  function discard(id) {
    if (!pending[id]) return;
    pendingBytes -= pending[id].receivedBytes;
    delete pending[id];
  }
  function report(reason, frame) {
    var key = (frame && frame.id ? String(frame.id) : '?') + ':' + reason;
    if (invalidReports[key]) return;
    if (Object.keys(invalidReports).length >= 128) delete invalidReports[Object.keys(invalidReports)[0]];
    invalidReports[key] = true;
    $.Msg('[AGHS_UI] invalid UI transfer: ' + reason);
    feedback('invalid', frame, reason);
  }

  subscribe.call(GameEvents, 'ahb_ui_fragment', function (frame) {
    try {
      var now = Date.now();
      ready();
      Object.keys(pending).forEach(function (id) {
        if (now - pending[id].started > 120000) discard(id);
      });
      Object.keys(completed).forEach(function (id) {
        if (now - completed[id] > 120000) delete completed[id];
      });
      var part = Number(frame.part), total = Number(frame.total), size = Number(frame.bytes);
      var chunk = frame.chunk === undefined ? 512 : Number(frame.chunk);
      if (typeof frame.id !== 'string' || !/^u[0-9a-f]+_[0-9a-f]+$/.test(frame.id) || frame.id.length > 96 ||
          typeof frame.event !== 'string' || frame.event.length > 256 ||
          !Number.isInteger(part) || !Number.isInteger(total) || part < 1 || part > total || total > 16384 ||
          (chunk !== 256 && chunk !== 512) ||
          !Number.isInteger(size) || size < 1 || size > 4194304 || total !== Math.ceil(size / chunk) ||
          typeof frame.hex !== 'string' || frame.hex.length > 1024 || frame.hex.length % 2 || /[^0-9a-f]/.test(frame.hex)) {
        report('dimensions', frame); return;
      }
      var nextSession = frame.id.split('_')[0];
      if (session !== nextSession) {
        session = nextSession;
        pending = Object.create(null); completed = Object.create(null); pendingBytes = 0;
        cache = Object.create(null); cacheBytes = 0;
        invalidReports = Object.create(null);
      }
      var expected = part === total ? (size - (total - 1) * chunk) * 2 : chunk * 2;
      if (frame.hex.length !== expected) { report('fragment_length', frame); return; }
      if (completed[frame.id]) return;
      var record = pending[frame.id];
      if (!record) {
        if (Object.keys(pending).length >= 128 || pendingBytes + frame.hex.length > 16777216) { report('capacity', frame); return; }
        record = pending[frame.id] = { id: frame.id, event: frame.event, total: total, size: size, chunk: chunk,
          sequence: parseInt(frame.id.split('_')[1], 16), parts: Object.create(null),
          count: 0, started: now, receivedBytes: 0 };
        feedback('receiving', frame);
      }
      if (record.event !== frame.event || record.total !== total || record.size !== size || record.chunk !== chunk) {
        discard(frame.id); report('inconsistent', frame); return;
      }
      if (Object.prototype.hasOwnProperty.call(record.parts, part)) {
        if (record.parts[part] !== frame.hex) { discard(frame.id); report('duplicate', frame); }
        return;
      }
      if (pendingBytes + frame.hex.length > 16777216) { discard(frame.id); report('capacity', frame); return; }
      record.parts[part] = frame.hex;
      record.count += 1;
      record.receivedBytes += frame.hex.length;
      pendingBytes += frame.hex.length;
      if (record.count !== total) return;
      var segments = [];
      for (var index = 1; index <= total; index++) segments.push(record.parts[index]);
      var hex = segments.join('');
      discard(frame.id);
      if (hex.length !== size * 2) { report('payload_length', frame); return; }
      var text = decodeURIComponent(hex.replace(/../g, function (pair) { return '%' + pair; }));
      var payload = JSON.parse(text);
      remember(record, text, now);
      if (Object.keys(completed).length >= 1024) delete completed[Object.keys(completed)[0]];
      completed[frame.id] = now || 1;
      var recipients = Object.keys(listeners).map(function (id) { return listeners[id]; });
      var delivered = 0;
      recipients.forEach(function (listener) {
        if (listener.name !== record.event) return;
        try { listener.delivered += 1; listener.callback(payload); delivered += 1; }
        catch (error) { report('callback', frame); }
      });
      feedback('complete', frame, null, delivered);
    } catch (error) { report('decode', frame); }
  });
})();
