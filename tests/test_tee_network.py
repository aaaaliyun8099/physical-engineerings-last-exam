import unittest
from tee_network import split_orthogonal_network


class NetworkTests(unittest.TestCase):
    def test_true_branch_endpoint_splits_host_and_preserves_quantities(self):
        e=[dict(start_mm=(100,200,300),end_mm=(1100,200,300),section_key="main"),
           dict(start_mm=(550,200,300),end_mm=(550,700,300),section_key="lateral")]
        g=split_orthogonal_network(e);self.assertEqual(len(g["straight"]),3);self.assertEqual(len(g["tees"]),1)
        self.assertEqual(g["tees"][0]["point_mm"],[550.,200.,300.])
        self.assertEqual(g["centreline_mm"],1500.)
        self.assertEqual(len(g["ends"]),3)
        self.assertEqual(g["straight"][g["tees"][0]["branch"]]["section_key"],"lateral")

    def test_unintentional_cross_and_disconnected_network_refused(self):
        e=[dict(start_mm=(0,0,0),end_mm=(1000,0,0),section_key="A"),
           dict(start_mm=(500,-100,0),end_mm=(500,100,0),section_key="A")]
        with self.assertRaisesRegex(ValueError,"interior crossing"):split_orthogonal_network(e)
        with self.assertRaisesRegex(ValueError,"other than"):split_orthogonal_network(e,[(500,0,0)])
        e[1].update(start_mm=(500,-100,30),end_mm=(500,100,30))
        with self.assertRaisesRegex(ValueError,"disconnected"):split_orthogonal_network(e)

    def test_retraced_subdivision_deduplicates_without_merging_different_sections(self):
        e=[dict(start_mm=(0,0,0),end_mm=(600,0,0),section_key="A"),dict(start_mm=(300,0,0),end_mm=(850,0,0),section_key="A")]
        g=split_orthogonal_network(e);self.assertEqual(len(g["straight"]),1);self.assertAlmostEqual(g["centreline_mm"],850.)
        e[1]["section_key"]="B"
        with self.assertRaisesRegex(ValueError,"incompatible"):split_orthogonal_network(e)
