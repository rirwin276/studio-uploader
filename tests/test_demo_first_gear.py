import json
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch
import anonymous_demo as demo
from fastapi import FastAPI
from fastapi.testclient import TestClient

def test_demo_first_gear():
    now = datetime.now(timezone.utc)
    h = 'team-demo-ab1234'
    token = 'local'
    state = dict(created_at=(now-timedelta(minutes=6)).isoformat(),expires_at=(now+timedelta(hours=48)).isoformat(),
                 source=demo.SOURCE,handle=h,status="anonymous_building",claim_status="unclaimed",store_status=demo.STORE_STATUS,
                 resume_token_hash=demo._token_hash(token))
    fields=dict(owner_customer_id="unclaimed",status="building",collection_handle=h,is_fully_ready="false")
    def product(i):
        return dict(id=str(i),tags=[h,'ss-anonymous-demo','ss-sport-starter','pinned--'+h],title="Player",
                    status="DRAFT",media={"nodes":[{"image":{"url":f'https://cdn.shopify.com/mockup_{h}_123_{s}_tan_1.jpg'}} for s in ("back","front")]})
    core=Mock(spec=['_shopify_graphql','_get_custom_shop','_shopify_rest_put'])
    core._get_custom_shop.return_value={'fields':fields}
    rows=[product(i) for i in range(7)]
    rows[2]['tags'].append('ss-preview-hidden')
    rows[3]['tags'].append('ss-incomplete-print-recipe')
    rows[4]['tags'].append('custom-build--other')
    rows[5]['media']['nodes'].pop()
    rows[6]['media']['nodes'][1]['image']['url']='https://cdn.shopify.com/mockup_other_123_front_tan_1.jpg'
    core._shopify_graphql.return_value={'products':{'nodes':rows}}
    with patch.object(demo,'_verify_token',return_value={'h':h}),patch.object(demo.outreach_tracking,'read',return_value=state):
        app=FastAPI()
        demo.install_anonymous_demo_routes(app,core)
        client=TestClient(app,headers={'Authorization':'Bearer '+token})
        path='/api/demo/status?gear=1'
        assert client.get(path,headers={'Authorization':'Bearer wrong'}).status_code==401
        assert 'first_gear' not in client.get('/api/demo/status').json()
        core._shopify_graphql.assert_not_called()
        result=client.get(path).json()
        assert result['phase']=='building' and len(result['first_gear'])==2 and 'preview_url' not in result
        assert '_back_' in result['first_gear'][0]['back']
        for obj,k,v in [(state,'created_at',(now-timedelta(seconds=290)).isoformat()),(state,'claim_status','claimed'),(state,'expires_at',now.isoformat()),(fields,'owner_customer_id','9'),(rows[1],'status','ARCHIVED')]:
            old=obj[k]
            obj[k]=v
            assert 'first_gear' not in client.get(path).json()
            obj[k]=old
        core._shopify_rest_put.assert_not_called()
        assert all('mutation' not in c.args[0] for c in core._shopify_graphql.call_args_list)
