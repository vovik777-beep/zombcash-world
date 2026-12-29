"""Mocked read-only wallet response; no RPC, wallet key or transaction is used."""
import ast
import asyncio
import os
import types
import sys
from pathlib import Path
from unittest.mock import patch

ROOT=Path(__file__).resolve().parent
if not (ROOT/'api_server.py').exists(): ROOT=ROOT.parent
def test_balance_handler():
    tree=ast.parse((ROOT/'api_server.py').read_text())
    func=next(node for node in tree.body if isinstance(node,ast.AsyncFunctionDef) and node.name=='sniper_wallet_balance')
    state={'bad':False,'duplicate':False,'burn':False,'position_error':False}
    wallet={'publicKey':'owner','walletId':'wallet'}
    rows=[{'position_id':'a','wallet_id':'wallet','mint':'parked','position_status':'parked','quantity':'0.5'},{'position_id':'old','wallet_id':'old','mint':'not_ours','position_status':'parked','quantity':'1'}]
    burn_id='b16fa1b6-aa49-4aad-92b8-be1fa6af605f'
    async def supabase(method,path,payload=None):
        if path.endswith('wallet_get'): return wallet
        if path.endswith('parked_positions'): return None if state['position_error'] else rows
        if path.endswith('asset_origins'):
            assert payload['p_wallet_id']=='wallet' and payload['p_mints']==['parked','untracked']
            return [{'mint':'parked','origin':'active_position','received':'0','available':'0','pending':False},{'mint':'untracked','origin':'unverified','received':'0','available':'0','pending':False}]
        if path.endswith('burn_receipts'):
            assert payload['p_telegram_id']==7 and payload['p_request_ids']==[burn_id]
            return [{'request_id':burn_id,'position_id':'a','status':'failed'}]
        raise AssertionError(path)
    async def burn_status(*args):
        if state['burn']: raise RuntimeError('unavailable')
        return []
    programs=['TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA','TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb']
    class Response:
        status=200
        def __init__(self,data):self.data=data
        async def __aenter__(self):return self
        async def __aexit__(self,*exc):pass
        async def json(self,**kwargs):return {'result':self.data}
    class Session:
        def __init__(self,**kwargs):pass
        async def __aenter__(self):return self
        async def __aexit__(self,*exc):pass
        def post(self,url,json,headers):
            if json['method']=='getBalance':return Response({'value':1000000})
            program=json['params'][1]['programId']
            def row(addr,mint,amount):
                return {'pubkey':addr,'account':{'owner':program,'data':{'parsed':{'info':{'owner':'owner','mint':mint,'tokenAmount':{'amount':amount,'decimals':6}}}}}}
            values=[row('a','parked','500000'),row('b','parked','100000'),row('c','zero','0')] if program==programs[0] else [row('d','untracked','3')]
            if state['bad']:values[0]['account']['data']['parsed']['info']['tokenAmount']['amount']='bad'
            if state['duplicate'] and program==programs[0]:values.append(values[0])
            return Response({'value':values})
    web=types.SimpleNamespace(json_response=lambda result,status=200,headers=None:(status,result))
    log=types.SimpleNamespace(warning=lambda *a,**k:None)
    ns={'web':web,'ALLOWED_ORIGIN':'site','_read_survivor_session':lambda request:7,'_supabase_request':supabase,'os':os,'asyncio':asyncio,'ClientTimeout':lambda **kw:None,'ClientSession':Session,'log':log,'_ACTIVE_PARKED_SELL_REQUESTS':set()}
    exec(compile(ast.Module(body=[func],type_ignores=[]),'handler','exec'),ns)
    request=types.SimpleNamespace(headers={'Origin':'site'},query={'burn_requests':burn_id})
    with patch.dict(sys.modules,{'sniper_wallet_burn': types.SimpleNamespace(reconcile_burn_status=burn_status)}):
        code,result=asyncio.run(ns['sniper_wallet_balance'](request))
        assert code==200 and result['burnAvailable'] and result['burnReceipts'][0]['status']=='failed'
        assert [x['mint'] for x in result['tokens']]==['parked','untracked']
        assert result['tokens'][0]['rawAmount']=='600000' and result['tokens'][0]['amount']=='0.6' and result['tokens'][0]['accounts']==2
        assert len(result['parkedPositions'])==1
        assert result['tokens'][0]['provenance']['origin']=='active_position'
        assert result['tokens'][1]['provenance']['origin']=='unverified'
        state['burn']=True
        code,result=asyncio.run(ns['sniper_wallet_balance'](request))
        assert code==200 and not result['burnAvailable'] and result['tokens']
        state['bad']=True
        assert asyncio.run(ns['sniper_wallet_balance'](request))[0]==502
        state['bad']=False;state['duplicate']=True
        assert asyncio.run(ns['sniper_wallet_balance'](request))[0]==502
        state['duplicate']=False;state['position_error']=True
        assert asyncio.run(ns['sniper_wallet_balance'](request))[0]==502
        state['position_error']=False
        assert asyncio.run(ns['sniper_wallet_balance'](types.SimpleNamespace(headers={'Origin':'site'},query={'burn_requests':'not-uuid'})))[0]==400

def test_burn_identity_guards():
    import uuid
    from decimal import Decimal, InvalidOperation
    tree=ast.parse((ROOT/'sniper_wallet_burn.py').read_text())
    funcs=[n for n in tree.body if isinstance(n,ast.AsyncFunctionDef) and n.name in ('handle_parked_burn','handle_parked_burn_preflight')]
    class BurnError(RuntimeError):
        def __init__(self,code): self.code=code
    ns=locals().copy()
    exec(compile(ast.Module(body=funcs,type_ignores=[]),'burn_handlers','exec'),ns)
    pos_id=str(uuid.uuid4())
    mint='mintA'
    pos={'position_id':pos_id,'wallet_id':'wallet','telegram_id':7,'position_status':'parked','mint':mint,'quantity':'1'}
    state={'positions':[pos]}
    async def db(method,path,payload=None):
        if path.endswith('wallet_get'):return {'walletId':'wallet','publicKey':'owner','status':'active','custodyMode':'managed'}
        if path.endswith('parked_positions'):return state['positions']
        raise AssertionError('Guard must stop before key lookup or execution')
    async def denied(handler,body,code):
        try:await handler(7,body,db)
        except BurnError as e:assert e.code==code,(e.code,code)
        else:raise AssertionError('Expected rejection')
    for name in ('handle_parked_burn','handle_parked_burn_preflight'):
        handler=ns[name]
        body={'confirmation':'BURN PARKED TOKEN','requestId':str(uuid.uuid4()),'positionId':pos_id,'mint':'wrong'}
        asyncio.run(denied(handler,body,'parked_burn_mint_mismatch'))
        body['mint']=mint
        state['positions']=[dict(pos,wallet_id='other')]
        asyncio.run(denied(handler,body,'current_parked_position_not_found'))
        state['positions']=[pos,dict(pos,position_id=str(uuid.uuid4()),position_status='open')]
        asyncio.run(denied(handler,body,'multiple_live_positions_for_mint'))
        state['positions']=[pos]

if __name__=='__main__':
    test_balance_handler()
    test_burn_identity_guards()
    print('Mocked wallet API regression tests passed.')
