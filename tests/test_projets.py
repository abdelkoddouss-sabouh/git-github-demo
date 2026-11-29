from datetime import datetime
from contextlib import redirect_stdout
from io import StringIO
import unittest
from unittest.mock import patch
import fakeredis
import mongomock
import redis
from projet_a.executer import executer
from projet_b1.cache import Boutique, HITS, MISSES, mesurer
from projet_b1.generer import generer, main as generer_cli
from projet_b1.demo import benchmark, demonstration_invalidation


class ProjetsTests(unittest.TestCase):
    def setUp(self):
        self.r = fakeredis.FakeRedis(decode_responses=True)
        self.c = mongomock.MongoClient().boutique.commandes
        self.c.create_index("reference", unique=True)
        self.b = Boutique(self.c, self.r)

    def doc(self, ref="CMD-1", ville="Rabat", montant=50):
        return {"reference": ref, "client": {"nom": "A", "ville": ville},
                "categorie": "Livre", "montant": montant, "tags": []}

    def test_benchmark_rejects_missing_reference_without_clearing_cache(self):
        self.c.insert_one(self.doc())
        self.b.commande_avec_cache("CMD-1")
        with self.assertRaisesRegex(ValueError, "CMD-073412 absente"):
            benchmark(self.b, repetitions=1)
        self.assertEqual(self.r.get(MISSES), "1")
        self.assertEqual(self.b.commande_avec_cache("CMD-1")["montant"], 50)
        self.assertEqual(self.r.get(HITS), "1")

    def test_benchmark_rejects_series_without_cache_hits(self):
        self.c.insert_one(dict(self.doc(), date=datetime(2026, 1, 1)))
        with self.assertLogs(level="WARNING"):
            with self.assertRaisesRegex(ValueError, "Reference : aucune lecture servie par Redis"):
                benchmark(self.b, repetitions=1, reference="CMD-1")

    def test_benchmark_rejects_incomplete_redis_counters(self):
        self.c.insert_one(self.doc())
        incrementer = self.r.incr

        def incrementer_sauf_miss(cle):
            if cle == MISSES:
                raise redis.ConnectionError("compteur indisponible")
            return incrementer(cle)

        with patch.object(self.r, "incr", side_effect=incrementer_sauf_miss):
            with self.assertLogs(level="WARNING"):
                with self.assertRaisesRegex(ValueError, "Reference : compteurs Redis incohérents"):
                    benchmark(self.b, repetitions=1, reference="CMD-1")
        self.assertEqual(self.r.get(HITS), "1")

    def test_non_json_mongo_document_is_returned_without_caching(self):
        date = datetime(2026, 1, 1)
        self.c.insert_one(dict(self.doc(), date=date))

        with self.assertLogs(level="WARNING"):
            resultat = self.b.commande_avec_cache("CMD-1")

        self.assertEqual(resultat["date"], date)
        self.assertIsNone(self.r.get("b1:commande:CMD-1:details"))
        self.assertEqual(self.r.get(MISSES), "1")
        self.assertIsNone(self.r.get(HITS))

    def test_cache_reloads_valid_json_with_wrong_result_type(self):
        self.c.insert_one(self.doc())
        reference = "b1:commande:CMD-1:details"
        categories = "b1:statistiques:categories:ca"
        villes = "b1:statistiques:top5:villes"
        self.r.mset({reference: "[]", categories: "null", villes: "{}"})

        self.assertEqual(self.b.commande_avec_cache("CMD-1")["montant"], 50)
        self.assertEqual(self.b.ca_avec_cache(), [{"_id": "Livre", "total": 50}])
        self.assertEqual(self.b.villes_avec_cache(), [{"_id": "Rabat", "commandes": 1}])
        self.assertEqual(self.r.get(MISSES), "3")
        self.assertIsNone(self.r.get(HITS))
        self.assertEqual(self.b.ca_avec_cache(), [{"_id": "Livre", "total": 50}])
        self.assertEqual(self.r.get(HITS), "1")

    def test_hit_miss_json_ttl(self):
        self.c.insert_one(self.doc())
        a = self.b.commande_avec_cache("CMD-1")
        self.assertNotIn("_id", a)
        self.assertEqual(a, self.b.commande_avec_cache("CMD-1"))
        self.assertEqual(self.r.get(HITS), "1")
        self.assertEqual(self.r.get(MISSES), "1")
        self.assertGreater(self.r.ttl("b1:commande:CMD-1:details"), 0)

    def test_invalidation_all_top_sizes_and_negative_cache(self):
        self.assertIsNone(self.b.commande_avec_cache("CMD-1"))
        self.b.ca_avec_cache()
        self.b.villes_avec_cache(1)
        self.b.villes_avec_cache(5)
        self.b.ajouter_commande(self.doc())
        self.assertEqual(self.b.ca_avec_cache()[0]["total"], 50)
        self.assertEqual(self.b.villes_avec_cache(1)[0]["_id"], "Rabat")
        self.assertEqual(self.b.villes_avec_cache(5)[0]["commandes"], 1)
        self.assertEqual(self.b.commande_avec_cache("CMD-1")["montant"], 50)

    def test_scan_failure_invalidates_known_keys_after_insert(self):
        self.assertIsNone(self.b.commande_avec_cache("CMD-1"))
        self.assertEqual(self.b.ca_avec_cache(), [])
        self.b.villes_avec_cache(5)
        with patch.object(self.r, "scan_iter", side_effect=redis.ConnectionError("scan failed")):
            with self.assertLogs(level="WARNING"):
                identifiant = self.b.ajouter_commande(self.doc())
        self.assertIsNotNone(identifiant)
        self.assertEqual(self.c.count_documents({}), 1)
        self.assertEqual(self.b.commande_avec_cache("CMD-1")["montant"], 50)
        self.assertEqual(self.b.ca_avec_cache(), [{"_id": "Livre", "total": 50}])
        # Les tops non parcourus restent bornés par leur TTL existant.
        self.assertGreater(self.r.ttl("b1:statistiques:top5:villes"), 0)

    def test_stale_then_invalidate(self):
        self.c.insert_one(self.doc())
        self.b.ca_avec_cache()
        self.c.insert_one(self.doc("CMD-2"))
        self.assertEqual(self.b.ca_avec_cache()[0]["total"], 50)
        self.b.invalider("CMD-2")
        self.assertEqual(self.b.ca_avec_cache()[0]["total"], 100)

    def test_invalidation_demo_preserves_existing_orders_and_refreshes_cache(self):
        self.c.insert_one(self.doc())
        sortie = StringIO()
        with redirect_stdout(sortie):
            demonstration_invalidation(self.b)

        self.assertIn("Après insertion directe (cache) : 50", sortie.getvalue())
        self.assertIn("Après insertion avec invalidation : 5050", sortie.getvalue())
        self.assertEqual(self.c.count_documents({}), 1)
        self.assertIsNone(self.b.commande_avec_cache("CMD-100001"))
        self.assertEqual(self.b.ca_avec_cache(), [{"_id": "Livre", "total": 50}])

    def test_invalidation_demo_reports_stale_result_and_cleans_up(self):
        self.c.insert_one(self.doc())
        with patch("projet_b1.demo.total_livre", side_effect=[50, 50, 50]):
            with redirect_stdout(StringIO()):
                with self.assertRaisesRegex(ValueError, "Invalidation non vérifiée"):
                    demonstration_invalidation(self.b)
        self.assertIsNone(self.c.find_one({"reference": "CMD-100001"}))
        self.assertEqual(self.c.count_documents({}), 1)

    def test_invalidation_demo_refuses_an_existing_example_reference(self):
        self.c.insert_one(self.doc("CMD-100001"))
        with self.assertRaisesRegex(ValueError, "CMD-100001 existe déjà"):
            demonstration_invalidation(self.b)

        self.assertEqual(self.c.count_documents({}), 1)
        self.assertEqual(self.b.commande_par_reference("CMD-100001"), self.doc("CMD-100001"))

    def test_cache_write_failure_still_returns_mongo_result(self):
        self.c.insert_one(self.doc())
        with patch.object(self.r, "set", side_effect=redis.ConnectionError("offline")):
            with self.assertLogs(level="WARNING"):
                resultat = self.b.commande_avec_cache("CMD-1")
        self.assertEqual(resultat, self.doc())
        self.assertIsNone(self.r.get("b1:commande:CMD-1:details"))
        self.assertEqual(self.r.get(MISSES), "1")
        self.assertEqual(self.b.commande_avec_cache("CMD-1"), resultat)
        self.assertEqual(self.b.commande_avec_cache("CMD-1"), resultat)
        self.assertEqual(self.r.get(MISSES), "2")
        self.assertEqual(self.r.get(HITS), "1")

    def test_duplicate_order_preserves_database_and_cached_results(self):
        self.b.ajouter_commande(self.doc())
        self.b.commande_avec_cache("CMD-1")
        self.b.ca_avec_cache()
        avant = {cle: self.r.get(cle) for cle in self.r.scan_iter("b1:*")}
        from pymongo.errors import DuplicateKeyError
        with self.assertRaises(DuplicateKeyError):
            self.b.ajouter_commande(self.doc(montant=999))
        self.assertEqual(self.c.count_documents({}), 1)
        self.assertEqual(self.b.commande_par_reference("CMD-1")["montant"], 50)
        self.assertEqual({cle: self.r.get(cle) for cle in self.r.scan_iter("b1:*")}, avant)

    def test_cached_missing_order_avoids_repeated_mongo_reads(self):
        with patch.object(self.c, "find_one", wraps=self.c.find_one) as chercher:
            self.assertIsNone(self.b.commande_avec_cache("ABSENTE"))
            self.assertIsNone(self.b.commande_avec_cache("ABSENTE"))
        chercher.assert_called_once_with({"reference": "ABSENTE"}, {"_id": 0})
        self.assertEqual(self.r.get(MISSES), "1")
        self.assertEqual(self.r.get(HITS), "1")
        self.assertGreater(self.r.ttl("b1:commande:ABSENTE:details"), 0)

    def test_expired_cache_reloads_updated_mongo_order(self):
        self.c.insert_one(self.doc())
        self.assertEqual(self.b.commande_avec_cache("CMD-1")["montant"], 50)
        self.c.update_one({"reference": "CMD-1"}, {"$set": {"montant": 75}})
        self.assertEqual(self.b.commande_avec_cache("CMD-1")["montant"], 50)
        # Simuler une entrée déjà expirée sans attendre les 60 secondes du TTL.
        self.r.pexpireat("b1:commande:CMD-1:details", 1)
        self.assertEqual(self.b.commande_avec_cache("CMD-1")["montant"], 75)
        self.assertEqual(self.r.get(MISSES), "2")
        self.assertEqual(self.r.get(HITS), "1")
        self.assertGreater(self.r.ttl("b1:commande:CMD-1:details"), 0)

    def test_mongo_read_failure_does_not_cache_a_missing_order(self):
        from pymongo.errors import AutoReconnect
        with patch.object(self.c, "find_one", side_effect=AutoReconnect("offline")):
            with self.assertRaises(AutoReconnect):
                self.b.commande_avec_cache("CMD-1")
        self.assertIsNone(self.r.get("b1:commande:CMD-1:details"))
        self.c.insert_one(self.doc())
        self.assertEqual(self.b.commande_avec_cache("CMD-1"), self.doc())
        self.assertEqual(self.r.get(MISSES), "2")
        self.assertIsNone(self.r.get(HITS))

    def test_cached_order_is_available_during_mongo_outage(self):
        self.c.insert_one(self.doc())
        self.b.commande_avec_cache("CMD-1")
        from pymongo.errors import AutoReconnect
        with patch.object(self.c, "find_one", side_effect=AutoReconnect("offline")) as chercher:
            self.assertEqual(self.b.commande_avec_cache("CMD-1"), self.doc())
        chercher.assert_not_called()
        self.assertEqual(self.r.get(HITS), "1")
        self.assertEqual(self.r.get(MISSES), "1")

    def test_invalidation_preserves_other_order_cache(self):
        self.c.insert_many([self.doc("CMD-1"), self.doc("CMD-2")])
        self.b.commande_avec_cache("CMD-1")
        self.b.commande_avec_cache("CMD-2")
        autre = self.r.get("b1:commande:CMD-2:details")
        self.b.invalider("CMD-1")
        self.assertIsNone(self.r.get("b1:commande:CMD-1:details"))
        self.assertEqual(self.r.get("b1:commande:CMD-2:details"), autre)
        with patch.object(self.c, "find_one") as chercher:
            self.assertEqual(self.b.commande_avec_cache("CMD-2"), self.doc("CMD-2"))
        chercher.assert_not_called()

    def test_redis_failure_reads_mongo(self):
        self.c.insert_one(self.doc())
        class Down:
            def get(self, key):
                raise redis.ConnectionError("offline")
        self.assertEqual(Boutique(self.c, Down()).commande_avec_cache("CMD-1")["montant"], 50)

    def test_corrupt_cache_and_scoped_clear(self):
        self.c.insert_one(self.doc())
        self.r.set("b1:commande:CMD-1:details", "{bad")
        self.assertEqual(self.b.commande_avec_cache("CMD-1")["montant"], 50)
        self.r.set("unrelated", "keep")
        self.b.vider_cache()
        self.assertEqual(self.r.get("unrelated"), "keep")
        self.assertEqual(list(self.r.scan_iter("b1:*")), [])

    def test_invalid_utf8_cache_is_replaced(self):
        self.c.insert_one(self.doc())
        key = "b1:commande:CMD-1:details"
        self.r.set(key, b"\xff")
        self.assertEqual(self.b.commande_avec_cache("CMD-1")["montant"], 50)
        self.assertEqual(self.r.get(MISSES), "1")
        self.assertEqual(self.b.commande_avec_cache("CMD-1")["montant"], 50)
        self.assertEqual(self.r.get(HITS), "1")

    def test_invalid_limits(self):
        for n in (0, -1, True, 1.5):
            with self.assertRaises(ValueError):
                self.b.villes_avec_cache(n)
        with self.assertRaises(ValueError):
            mesurer(lambda: None, 0)

    def test_measure_rejects_invalid_repetitions_before_calling_function(self):
        from unittest.mock import Mock
        fonction = Mock()
        for repetitions in (0, -1, True, 1.5, "2", None):
            with self.subTest(repetitions=repetitions):
                with self.assertRaisesRegex(ValueError, "entier positif"):
                    mesurer(fonction, repetitions)
        fonction.assert_not_called()

    def test_generator_rejects_invalid_counts_before_database_access(self):
        from unittest.mock import Mock
        collection = Mock()
        for nombre in (0, -1, True, 1.5, "12", None):
            with self.subTest(nombre=nombre):
                with self.assertRaisesRegex(ValueError, "entier positif"):
                    generer(collection, nombre)
        collection.count_documents.assert_not_called()
        collection.insert_many.assert_not_called()

    def test_generator_cli_accepts_small_dataset(self):
        with patch("sys.argv", ["generer", "--nombre", "3"]):
            with patch("projet_b1.generer.connecter", return_value=self.b):
                with redirect_stdout(StringIO()):
                    generer_cli()
        self.assertEqual(self.c.count_documents({}), 3)

    def test_generator_flushes_final_partial_batch_reproducibly(self):
        autre = mongomock.MongoClient().boutique.commandes
        with patch.object(self.c, "insert_many", wraps=self.c.insert_many) as inserer:
            self.assertEqual(generer(self.c, 1001), 1001)
        self.assertEqual([len(appel.args[0]) for appel in inserer.call_args_list], [1000, 1])
        self.assertEqual(generer(autre, 1001), 1001)
        projection = {"_id": 0}
        self.assertEqual(list(self.c.find({}, projection).sort("reference")),
                         list(autre.find({}, projection).sort("reference")))
        self.assertIsNotNone(self.c.find_one({"reference": "CMD-001001"}))

    def test_generator_preserves_existing_data(self):
        self.assertEqual(generer(self.c, 12), 12)
        with self.assertRaises(ValueError):
            generer(self.c, 12)
        self.assertEqual(self.c.count_documents({}), 12)

    def test_quiz_unclosed_transaction_is_reported_and_discarded(self):
        with patch("projet_a.executer.COMMANDES") as fichier:
            fichier.read_text.return_value = "MULTI\nSET quiz:incomplete 1\n"
            with self.assertRaisesRegex(ValueError, "EXEC manquant"):
                executer(self.r, afficher=False)
        self.assertIsNone(self.r.get("quiz:incomplete"))
        self.assertTrue(self.r.ping())

    def test_quiz_rejects_invalid_transaction_boundaries(self):
        scripts = [
            ("# commentaire\nexec\n", "Ligne 2 : EXEC sans MULTI"),
            ("multi\nSET quiz:pending 1\nmulti\nexec\n", "Ligne 3 : MULTI imbriqué"),
        ]
        for script, erreur in scripts:
            with self.subTest(erreur=erreur):
                with patch("projet_a.executer.COMMANDES") as fichier:
                    fichier.read_text.return_value = script
                    with self.assertRaisesRegex(ValueError, erreur):
                        executer(self.r, afficher=False)
                self.assertIsNone(self.r.get("quiz:pending"))

    def test_quiz_rejects_arguments_on_transaction_commands(self):
        for script, erreur in [
            ("MULTI extra\nSET quiz:pending 1\nEXEC\n", "Ligne 1 : MULTI"),
            ("MULTI\nSET quiz:pending 1\nEXEC extra\n", "Ligne 3 : EXEC"),
        ]:
            with self.subTest(erreur=erreur):
                with patch("projet_a.executer.COMMANDES") as fichier:
                    fichier.read_text.return_value = script
                    with self.assertRaisesRegex(ValueError, erreur + " ne prend aucun argument"):
                        executer(self.r, afficher=False)
                self.assertIsNone(self.r.get("quiz:pending"))

    def test_quiz_reports_unclosed_quotes_and_discards_pending_commands(self):
        with patch("projet_a.executer.COMMANDES") as fichier:
            fichier.read_text.return_value = 'MULTI\nSET quiz:pending 1\nSET quiz:text "incomplet\nEXEC\n'
            with self.assertRaisesRegex(ValueError, "Ligne 3 : syntaxe invalide"):
                executer(self.r, afficher=False)
        self.assertIsNone(self.r.get("quiz:pending"))

    def test_quiz_preserves_keys_outside_demo(self):
        self.r.set("application:configuration", "conserver")
        self.r.hset("joueur:j7:profil", mapping={"pseudo": "Autre", "parties": "9"})
        executer(self.r, afficher=False)
        self.assertEqual(self.r.get("application:configuration"), "conserver")
        self.assertEqual(self.r.hgetall("joueur:j7:profil"),
                         {"pseudo": "Autre", "parties": "9"})

    def test_quiz_command_parsing_preserves_quoted_values_and_comments(self):
        script = (
            "# commentaire seul\n\n"
            'SET quiz:message "Bonjour tout le monde # quiz" # commentaire\n'
            'MULTI # transaction\nSET quiz:autre "deux mots"\nEXEC # fin\n'
        )
        with patch("projet_a.executer.COMMANDES") as fichier:
            fichier.read_text.return_value = script
            executer(self.r, afficher=False)
        self.assertEqual(self.r.get("quiz:message"), "Bonjour tout le monde # quiz")
        self.assertEqual(self.r.get("quiz:autre"), "deux mots")

    def test_quiz_pairs_players_in_fifo_order(self):
        sortie = StringIO()
        with redirect_stdout(sortie):
            executer(self.r)

        duels = [
            ligne for ligne in sortie.getvalue().splitlines()
            if ligne.startswith("LPOP file:duels:attente ")
        ]
        self.assertEqual(duels, [
            "LPOP file:duels:attente 2 -> ['j3', 'j1']",
            "LPOP file:duels:attente 2 -> ['j5', 'j2']",
            "LPOP file:duels:attente 2 -> ['j4', 'j6']",
        ])

    def test_quiz_exact_scores_badges_and_rerun(self):
        # Le reset doit aussi remplacer les anciens profils, même avec un type incompatible.
        self.r.set("joueur:j1:profil", "ancien-format")
        self.r.hset("joueur:j2:profil", "champ_obsolete", "reste")
        for _ in range(2):
            executer(self.r, afficher=False)
            self.assertEqual(self.r.zrevrange("classement:general:points", 0, -1, withscores=True),
                             [("j2", 73), ("j1", 55), ("j4", 46), ("j3", 43), ("j6", 15), ("j5", 8)])
            self.assertEqual(self.r.get("plateforme:quiz:parties"), "5")
            self.assertEqual(self.r.hget("joueur:j4:profil", "parties"), "2")
            self.assertIsNone(self.r.hget("joueur:j2:profil", "champ_obsolete"))
            self.assertEqual(self.r.llen("file:duels:attente"), 0)
            self.assertEqual(self.r.smembers("badge:invaincu:joueurs"), {"j2"})
            self.assertEqual(self.r.sdiff("plateforme:quiz:joueurs",
                                         "badge:premiere-victoire:joueurs",
                                         "badge:rapide:joueurs", "badge:invaincu:joueurs"), {"j6"})
            self.assertGreater(self.r.ttl("session:j1:active"), 0)


if __name__ == "__main__":
    unittest.main()

