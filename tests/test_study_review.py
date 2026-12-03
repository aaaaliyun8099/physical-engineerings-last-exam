import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock,patch
from study_review import review_study

class ReviewTest(unittest.IsolatedAsyncioTestCase):
    async def test_rereads_authoritative_path_and_rechecks_after_repair(self):
        with tempfile.TemporaryDirectory() as td:
            base=Path(td)
            class Session:
                workdir=td
                final_message='original'
                def time_left(self):return 300
                log=AsyncMock()
            sess=Session()
            (base/'request.json').write_text(json.dumps({'path':'scratch.zip','rules_path':'source-rules.json'}))
            async def capture(_s,q):
                self.assertEqual(q['path'],'publish/study.zip')
                self.assertEqual(q['rules_path'],'source-rules.json')
                return outcomes.pop(0)
            outcomes=[{'status':'failed','checks':10,'issues':[{'check':'length','observed':2,'expected':3}],'unverified':{}},
                      {'status':'passed','checks':11,'issues':[],'unverified':{}}]
            fn=AsyncMock(return_value='stop')
            with patch('study_review.inspect',capture):
                await review_study(sess,base/'request.json',base/'contract',[{'path':'publish/study.zip'}],fn)
            self.assertEqual(fn.await_count,1)
            self.assertIn('11 independent',sess.final_message)
    async def test_repeated_unknown_does_not_trigger_infinite_repairs(self):
        with tempfile.TemporaryDirectory() as td:
            base=Path(td)
            class Session:
                workdir=td
                final_message=''
                log=AsyncMock()
                def time_left(self):return 180
            sess=Session();fn=AsyncMock()
            with patch('study_review.inspect',AsyncMock(return_value={'status':'unverified','checks':2,'issues':[],'unverified':{'no evidence':1}})):
                await review_study(sess,base/'r',base/'c',[],fn)
            self.assertEqual(fn.await_count,1)
            self.assertIn('unverified',sess.final_message)
