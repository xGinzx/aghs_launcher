// Synthetic Panorama context for the transport tests. SPDX-License-Identifier: MIT
const fs = require('fs');
const vm = require('vm');
const path = require('path');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const native = new Map();
let next = 1;
const received = [], errors = [], scheduled = [], reports = [];
let now = Date.now();
const events = {
  Subscribe: function (name, callback) { const id = next++; native.set(id, {name, callback}); return id; },
  Unsubscribe: function (id) { native.delete(id); },
  SendCustomGameEventToServer: function (name, data) { reports.push({name, data}); }
};
const context = vm.createContext({GameEvents: events, Date: { now: function () { return now; } }, $: {
  Msg: function (message) { errors.push(message); },
  Schedule: function (delay, callback) { scheduled.push(callback); }
}});
const source = fs.readFileSync(path.join(__dirname, '../panorama/ui_transport.js'), 'utf8');
vm.runInContext(source, context);
vm.runInContext(source, context); // Repeated inclusion must not install two receivers.
let id;
function subscribe() {
  id = events.Subscribe(input.event, function (data) { received.push(data); });
  if (input.unsubscribe) events.Unsubscribe(id);
}
if (!input.lateSubscribe) subscribe();
function emit(name, data) {
  Array.from(native.values()).forEach(function (entry) { if (entry.name === name) entry.callback(data); });
}
input.messages.forEach(function (message) { emit(message.name, message.data); });
now += input.afterTransferDelayMs || 0;
if (input.lateSubscribe) subscribe();
(input.afterSubscribeMessages || []).forEach(function (message) { emit(message.name, message.data); });
while (scheduled.length) scheduled.shift()();
process.stdout.write(JSON.stringify({received, errors, reports}));
