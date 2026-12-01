"""Lua-to-JavaScript UI delivery and resource tests. SPDX-License-Identifier: MIT"""
import json
from pathlib import Path
import shutil
import struct
import subprocess
import unittest

from resources import inject_script, script_data

try:
    from lupa.lua51 import LuaRuntime
except ImportError:
    LuaRuntime = None

ROOT = Path(__file__).resolve().parents[1]


class ResourceTests(unittest.TestCase):
    def test_patched_script_preserves_metadata_and_strict_mode(self):
        metadata, script = b'metadata with relative fields', b"'use strict';\nvar fixture = 1;"
        header = struct.pack('<IHHII', 48 + len(metadata) + len(script), 12, 4, 8, 2)
        data = header + struct.pack('<4sII', b'RED2', 28, len(metadata))
        data += struct.pack('<4sII', b'DATA', 16 + len(metadata), len(script))
        data += b'\0' * 8 + metadata + script
        patched = inject_script(data, b'fixture_transport();')
        _, blocks, result = script_data(patched)
        self.assertTrue(result.startswith(b"'use strict';\nfixture_transport();"))
        self.assertIn(b'var fixture = 1;', result)
        record = next(b for b in blocks if b[1] == b'RED2')
        self.assertEqual(patched[record[2]:record[2] + record[3]], metadata)


@unittest.skipUnless(LuaRuntime and shutil.which('node'), 'Optional Lua runtime and Node.js required')
class UITransportTests(unittest.TestCase):
    def setUp(self):
        self.lua = LuaRuntime(encoding=None, unpack_returned_tuples=True)
        self.messages = []
        self.targets = []
        self.logs = []
        self.lua.globals()[b'capture'] = self.capture
        self.lua.globals()[b'fixture_log'] = self.logs.append
        self.lua.execute(b'''
            RealTime=function() return 10 end
            IsServer=function() return true end
            print_Engine=function(value) fixture_log(value) end
            fixture_token=string.rep('a',32)
            LoadKeyValues=function()return {token=fixture_token}end
            fixture_player={IsNull=function() return false end, GetTeamNumber=function() return 2 end,
                GetPlayerID=function()return 0 end}
            local entity={SetContextThink=function(self,name,fn) fixture_think=fn end}
            GameRules={GetGameModeEntity=function()return entity end}
            PlayerResource={GetPlayer=function(self,id) if id==0 then return fixture_player end end}
            CustomGameEventManager={
                Send_ServerToPlayer=function(self,player,name,data) capture(name,data,player:GetPlayerID()) end,
                RegisterListener=function(self,name,fn) return 17 end
            }
            fixture_native_manager=CustomGameEventManager
        ''')
        self.transport = self.lua.execute((ROOT / 'lua' / 'ui_transport.lua').read_bytes())
        self.transport.install()

    def capture(self, name, data, player_id):
        def native(value):
            if isinstance(value, bytes): return value.decode('utf-8')
            if hasattr(value, 'items'): return {str(native(k)): native(v) for k, v in value.items()}
            return value
        self.messages.append({'name': name.decode(), 'data': native(data)})
        self.targets.append(int(player_id))

    def pump(self):
        sizes = []
        for _ in range(5000):
            before = len(self.messages)
            pending = self.transport.pump()
            sizes.append(sum(len(json.dumps(m).encode()) for m in self.messages[before:]))
            if pending is None:
                return sizes
        self.fail('UI queue failed to drain')

    def receive(self, messages=None, unsubscribe=False, event='fixture_inventory', late_subscribe=False,
                after_subscribe=None, delay_ms=0):
        result = subprocess.run(['node', str(ROOT / 'tests' / 'ui_receiver_runner.js')],
                                input=json.dumps({'event': event, 'messages': messages or self.messages,
                                                  'unsubscribe': unsubscribe,
                                                  'lateSubscribe': late_subscribe,
                                                  'afterSubscribeMessages': after_subscribe or [],
                                                  'afterTransferDelayMs': delay_ms}), text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_large_inventory_is_chunked_and_reassembled_without_loss(self):
        self.lua.globals()[b'fixture_text'] = ('quoted " slash \\ Unicode \u96ea ' * 22000).encode()
        self.lua.execute(b'''
            fixture_data={text=fixture_text, flags={enabled=true}, [1]={id=123}, empty={}}
            CustomGameEventManager:Send_ServerToPlayer(fixture_player,'fixture_inventory',fixture_data)
            fixture_data.text='changed after enqueue'
        ''')
        sizes = self.pump()
        self.assertGreater(len(self.messages), 100)
        self.assertGreater(len(sizes), 10)
        self.assertTrue(all(m['name'] == 'ahb_ui_fragment' for m in self.messages))
        self.assertLess(max(len(json.dumps(m).encode()) for m in self.messages), 900)
        # Deliberately reorder fragments and repeat them to check assembly and replay suppression.
        result = self.receive(list(reversed(self.messages)) + self.messages)
        self.assertFalse(result['errors'])
        self.assertEqual(len(result['received']), 1)
        payload = result['received'][0]
        self.assertEqual(payload['text'], self.lua.globals()[b'fixture_text'].decode())
        self.assertEqual(payload['1'], {'id': 123})
        self.assertEqual(payload['empty'], {})
        self.assertTrue(payload['flags']['enabled'])

    def test_small_events_are_snapshotted_and_native_methods_still_forward(self):
        self.lua.execute(b'''
            local data={value=1}
            CustomGameEventManager:Send_ServerToPlayer(fixture_player,'fixture_inventory',data)
            data.value=2
            assert(CustomGameEventManager:RegisterListener('event',function()end)==17)
        ''')
        self.assertFalse(self.messages)
        self.pump()
        self.assertEqual(self.messages, [{'name':'fixture_inventory','data':{'value':1}}])
        self.assertEqual(self.receive()['received'], [{'value':1}])
        self.assertEqual(self.receive(unsubscribe=True)['received'], [])

    def test_incomplete_and_invalid_transfers_do_not_reach_ui(self):
        self.lua.globals()[b'fixture_text'] = b'x' * 10000
        self.lua.execute(b"CustomGameEventManager:Send_ServerToPlayer(fixture_player,'fixture_inventory',{text=fixture_text})")
        self.pump()
        self.assertEqual(self.receive(self.messages[:-1])['received'], [])
        malformed = json.loads(json.dumps(self.messages))
        malformed[0]['data']['hex'] = 'zz'
        result = self.receive(malformed)
        self.assertEqual(result['received'], [])
        self.assertTrue(result['errors'])

    def test_invalid_players_are_removed_before_sending(self):
        self.lua.execute(b'''
            CustomGameEventManager:Send_ServerToPlayer(fixture_player,'fixture_inventory',{value=1})
            fixture_player.IsNull=function()return true end
        ''')
        self.pump()
        self.assertFalse(self.messages)

    def test_pending_full_state_requests_coalesce_to_latest_snapshot(self):
        self.lua.execute(b'''
            local first={text=string.rep('a',10000), version=1}
            CustomGameEventManager:Send_ServerToPlayer(fixture_player,'GetPlayerRelicData_feedback',first)
            for i=1,20 do
                CustomGameEventManager:Send_ServerToPlayer(fixture_player,'GetPlayerRelicData_feedback',
                    {version=2,text=string.rep('b',10000)})
            end
        ''')
        self.pump()
        self.assertEqual(len({m['data']['id'] for m in self.messages}), 1)
        received = self.receive(event='GetPlayerRelicData_feedback')['received']
        self.assertEqual(received, [{'version':2,'text':'b'*10000}])

    def test_scroll_transfer_finishes_before_large_inventory(self):
        self.lua.execute(b'''
            CustomGameEventManager:Send_ServerToPlayer(fixture_player,'fixture_inventory',{text=string.rep('r',520000)})
            CustomGameEventManager:Send_ServerToPlayer(fixture_player,'fixture_scrolls',{text=string.rep('s',16000)})
        ''')
        for _ in range(50):
            self.transport.pump()
            scrolls = [m['data'] for m in self.messages if m['data']['event']=='fixture_scrolls']
            if scrolls and scrolls[-1]['part']==scrolls[-1]['total']:
                break
        else:
            self.fail('Scrolls waited behind the full inventory')
        inventory = [m['data'] for m in self.messages if m['data']['event']=='fixture_inventory']
        self.assertLess(inventory[-1]['part'],inventory[-1]['total'])
        self.assertEqual(self.receive(event='fixture_scrolls')['received'],[{'text':'s'*16000}])
        self.pump()

    def test_inflight_snapshot_keeps_one_pending_copy_for_new_subscribers(self):
        self.lua.execute(b'''
            local data={text=string.rep('x',30000)}
            CustomGameEventManager:Send_ServerToPlayer(fixture_player,'GetPlayerRelicData_feedback',data)
        ''')
        self.transport.pump()
        self.lua.execute(b'''
            for i=1,20 do
                CustomGameEventManager:Send_ServerToPlayer(fixture_player,'GetPlayerRelicData_feedback',
                    {text=string.rep('x',30000)})
            end
        ''')
        self.pump()
        ids=[]
        for message in self.messages:
            key=message['data']['id']
            if key not in ids: ids.append(key)
        self.assertEqual(len(ids),2)
        self.assertEqual(len(self.receive(event='GetPlayerRelicData_feedback')['received']),2)

    def test_inventory_snapshot_replays_when_panel_subscribes_after_transfer(self):
        self.lua.execute(b'''
            CustomGameEventManager:Send_ServerToPlayer(fixture_player,'GetPlayerRelicData_feedback',
                {text=string.rep('r',20000),revision=1})
        ''')
        self.pump()
        result=self.receive(event='GetPlayerRelicData_feedback',late_subscribe=True)
        self.assertEqual(len(result['received']),1)
        self.assertEqual(result['received'],[{'text':'r'*20000,'revision':1}])
        self.assertFalse(result['errors'])

    def test_actions_do_not_replay_when_panel_subscribes_after_transfer(self):
        self.lua.execute(b'''
            CustomGameEventManager:Send_ServerToPlayer(fixture_player,'fixture_action',
                {text=string.rep('a',20000)})
        ''')
        self.pump()
        self.assertEqual(self.receive(event='fixture_action',late_subscribe=True)['received'],[])

    def test_unsubscribed_late_panel_does_not_receive_cached_snapshot(self):
        self.lua.execute(b'''
            CustomGameEventManager:Send_ServerToPlayer(fixture_player,'GetPlayerWorldConnectorData_feedback',
                {text=string.rep('s',12000)})
        ''')
        self.pump()
        result=self.receive(event='GetPlayerWorldConnectorData_feedback',late_subscribe=True,unsubscribe=True)
        self.assertEqual(result['received'],[])

    def test_expired_snapshot_does_not_replay_to_late_panel(self):
        self.lua.execute(b'''
            CustomGameEventManager:Send_ServerToPlayer(fixture_player,'GetPlayerRelicData_feedback',
                {text=string.rep('r',8000)})
        ''')
        self.pump()
        result=self.receive(event='GetPlayerRelicData_feedback',late_subscribe=True,delay_ms=120001)
        self.assertEqual(result['received'],[])

    def test_live_update_wins_over_a_deferred_cached_snapshot(self):
        self.lua.execute(b'''
            CustomGameEventManager:Send_ServerToPlayer(fixture_player,'GetPlayerRelicData_feedback',
                {text=string.rep('a',8000),revision=1})
        ''')
        self.pump()
        boundary=len(self.messages)
        self.lua.execute(b'''
            CustomGameEventManager:Send_ServerToPlayer(fixture_player,'GetPlayerRelicData_feedback',
                {text=string.rep('b',8000),revision=2})
        ''')
        self.pump()
        result=self.receive(self.messages[:boundary],event='GetPlayerRelicData_feedback',late_subscribe=True,
                            after_subscribe=self.messages[boundary:])
        self.assertEqual(len(result['received']),1)
        self.assertEqual(result['received'][0]['revision'],2)

    def test_two_clients_receive_separate_inventories_with_late_remote_panel(self):
        self.lua.execute(b'''
            fixture_friend={IsNull=function()return false end, GetTeamNumber=function()return 2 end,
                GetPlayerID=function()return 1 end}
            CustomGameEventManager:Send_ServerToPlayer(fixture_player,'GetPlayerRelicData_feedback',
                {text=string.rep('h',488000),owner=0})
            CustomGameEventManager:Send_ServerToPlayer(fixture_friend,'GetPlayerRelicData_feedback',
                {text=string.rep('f',561000),owner=1})
        ''')
        self.pump()
        for player in (0,1):
            messages=[message for message,target in zip(self.messages,self.targets) if target==player]
            # Model independent clients and whole-event serialization over a network.
            messages=json.loads(json.dumps(messages))
            result=self.receive(list(reversed(messages)),event='GetPlayerRelicData_feedback',
                                late_subscribe=player==1)
            self.assertFalse(result['errors'])
            self.assertEqual(len(result['received']),1)
            self.assertEqual(result['received'][0]['owner'],player)
            self.assertEqual(len(result['received'][0]['text']),488000 if player==0 else 561000)

    def test_host_session_token_prevents_transfer_id_reuse(self):
        self.lua.execute(b'''
            CustomGameEventManager:Send_ServerToPlayer(fixture_player,'fixture_inventory',
                {text=string.rep('a',5000)})
        ''')
        self.pump()
        first_id=self.messages[0]['data']['id']
        self.lua.execute(b"fixture_token=string.rep('b',32);CustomGameEventManager=fixture_native_manager")
        second=self.lua.execute((ROOT/'lua'/'ui_transport.lua').read_bytes())
        second.install()
        second.send(self.lua.globals()[b'fixture_player'],b'fixture_inventory',
                    self.lua.table_from({b'text':b'b'*5000}))
        boundary=len(self.messages)
        while second.pump() is not None:
            pass
        self.assertNotEqual(first_id,self.messages[boundary]['data']['id'])

    def test_client_receipts_are_logged_only_for_the_correct_player(self):
        self.lua.execute(b'''
            CustomGameEventManager:Send_ServerToPlayer(fixture_player,'GetPlayerRelicData_feedback',
                {text=string.rep('r',8000)})
        ''')
        self.pump()
        result=self.receive(event='GetPlayerRelicData_feedback')
        report=next(item['data'] for item in result['reports'] if item['data']['phase']=='complete')
        def send_report(player):
            fields={key.encode():value.encode() if isinstance(value,str) else value for key,value in report.items()}
            fields[b'PlayerID']=player
            self.transport.receive_report(0,self.lua.table_from(fields))
        send_report(1)
        self.assertFalse(any(b'] received player=' in line for line in self.logs))
        send_report(0)
        self.assertTrue(any(b'] received player=0' in line and b'listeners=1' in line for line in self.logs))

    def test_corrupt_fragment_reports_a_reason_without_payload_contents(self):
        self.lua.execute(b'''
            CustomGameEventManager:Send_ServerToPlayer(fixture_player,'GetPlayerRelicData_feedback',
                {text=string.rep('r',8000)})
        ''')
        self.pump()
        malformed=json.loads(json.dumps(self.messages))
        malformed[0]['data']['hex']='zz'
        result=self.receive(malformed,event='GetPlayerRelicData_feedback')
        failures=[item['data'] for item in result['reports'] if item['data']['phase']=='invalid']
        self.assertEqual(len(failures),1)
        self.assertEqual(failures[0]['reason'],'dimensions')
        self.assertNotIn('hex',failures[0])


if __name__ == '__main__':
    unittest.main()
