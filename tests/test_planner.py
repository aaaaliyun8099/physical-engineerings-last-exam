import math
import unittest

from rectilinear_planner import plan_service_networks


def two_bank_scene():
    return {"unit":"mm","axis":"x","bounds":[0,0,12500,8100],
            "rows":[{"id":"bank"+str(i),"start":1700,"end":10200,"cross":k}
                    for i,k in enumerate([1800,2500,4900,5600])],
            "services":[{"name":"drain","entry":[0,2100],"levels":[2100,3300],
                         "width":90,"height":90,"bend_radius":180,
                         "row_reach":570,"row_fraction":.72,
                         "terminals":[{"id":"pump","box":[8800,4800,9000,5000],"reach":1350}]}],
            "obstacles":[{"box":[3900,3400,0,4750,4500,4000],"clearance":55},
                         {"box":[0,0,3250,12500,8100,3350],"clearance":20}]}


def rotated_scene():
    # Plan along world Y using metres, with a translated origin and asymmetric rows.
    return {"unit":"m","axis":"y","bounds":[-5,20,8,42],
            "rows":[{"id":"south-"+str(i),"start":23.5 if i%2 else 24.2,"end":39.4,"cross":c}
                    for i,c in enumerate([-1.,.6,4.4,5.8])],
            "services":[{"name":"optical","entry":[-.3,20],"levels":[3.4],"width":.26,"height":.12,
                         "bend_radius":.42,"row_reach":1.2,"row_fraction":.68,
                         "terminals":[{"id":"cabinet","box":[4.,33.,3.3,4.7,34.,3.5],"reach":1.5}]}],
            "obstacles":[{"box":[1.4,31.,0.,2.1,32.8,6.],"clearance":.12}]}


class PlannerTests(unittest.TestCase):
    def check_route(self, scene, expected):
        ans=plan_service_networks(scene,beam_width=6)
        self.assertEqual(ans["status"],"planned",ans)
        route=ans["services"][expected]
        self.assertGreaterEqual(min(route["row_coverage"].values()),scene["services"][0]["row_fraction"]-1e-9)
        self.assertGreaterEqual(route["minimum_static_obstacle_margin_mm"],-1e-5)
        self.assertEqual(len(route["elbows"]),len(route["segments"])-1)
        for elbow,left,right in zip(route["elbows"],route["segments"],route["segments"][1:]):
            self.assertEqual(elbow["tangencies_mm"],[left["end_mm"],right["start_mm"]])
        length=sum(s["length_mm"] for s in route["segments"])+sum(e["radius_mm"]*math.pi/2 for e in route["elbows"])
        self.assertAlmostEqual(length,route["measured_length_mm"],places=4)
        return route

    def test_tier_filter_and_terminals(self):
        route=self.check_route(two_bank_scene(),"drain")
        self.assertEqual(route["level_mm"],2100)
        self.assertEqual(route["entry_mm"],[0,2100,2100])
        self.assertLessEqual(route["terminal_gap_mm"]["pump"],1350.0001)

    def test_metre_y_axis_and_translated_coordinates(self):
        route=self.check_route(rotated_scene(),"optical")
        self.assertEqual(route["entry_mm"],[-300,20000,3400])
        self.assertLessEqual(route["terminal_gap_mm"]["cabinet"],1500.0001)

    def test_two_services_stay_separated(self):
        s=two_bank_scene()
        other=dict(s["services"][0],name="power",width=130,height=70,levels=[2900],terminals=[])
        s["services"].append(other);s["separations"]=[{"services":["drain","power"],"minimum":400}]
        ans=plan_service_networks(s,beam_width=4)
        self.assertEqual(ans["status"],"planned",ans)
        self.assertGreaterEqual(ans["pair_clearances"][0]["minimum_box_gap_mm"],400)

    def test_impossible_physical_entry_and_no_unsubstantiated_plan(self):
        s=two_bank_scene()
        s["obstacles"]=[{"box":[0,0,0,12500,8100,6000]}]
        self.assertEqual(plan_service_networks(s)["status"],"no_plan")
        s["services"][0]["row_fraction"]=0
        self.assertEqual(plan_service_networks(s)["status"],"invalid")


if __name__=="__main__":
    unittest.main()
