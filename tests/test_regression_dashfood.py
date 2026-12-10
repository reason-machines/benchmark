"""The DashFood regression tasks, run in this process: the app from each task's own folder,
its reference solution and its verifier. Run: uv run --python 3.12 python -m unittest discover tests

The oracle and nop runs here are what Harbor's oracle and nop agents do in the task
container; the wrong-order cases check that each mistake fails, and on which checks.
"""
import contextlib
import importlib.util
import io
import json
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import tomllib
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REGRESSION = Path(__file__).resolve().parent.parent / "regression"
ORDER, OUT_OF_STOCK = "doordash-order-mock", "doordash-out-of-stock-mock"

sys.path.insert(0, str(REGRESSION))
import sync_tasks  # noqa: E402


def load(task: str, relative: str):
    """A module from a task's folder: the copy Harbor would build or upload."""
    path = REGRESSION / "tasks" / task / relative
    spec = importlib.util.spec_from_file_location(f"{task.replace('-', '_')}_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def task_json(task: str, relative: str) -> dict:
    return json.loads((REGRESSION / "tasks" / task / relative).read_text())


class World:
    """One trial's container, in this process: a fresh DashFood, an answer file, the verifier."""

    def __init__(self, task: str, edit_seed=None):
        self.task = task
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.app_module = load(task, "environment/dashfood/app.py")
        self.verifier = load(task, "tests/verify.py")
        self.solution = load(task, "solution/place_order.py")
        self.seed = task_json(task, "environment/dashfood/seed.json")
        if edit_seed:
            edit_seed(self.seed)
        self.seed_path, self.db, self.answer = self.dir / "seed.json", self.dir / "dashfood.db", self.dir / "answer.txt"
        self.seed_path.write_text(json.dumps(self.seed))
        self.expected = task_json(task, "tests/expected.json")
        self.server = None
        self.start()

    def start(self):
        """Start the app on the store as it is; a second start is a restarted app process."""
        self.stop()
        self.server = self.app_module.make_server(self.seed_path, self.db, port=0)
        self.server.RequestHandlerClass.log_message = lambda *args: None  # the request log, not needed here
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.client = self.solution.Client(self.url)

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server.RequestHandlerClass.app.db.close()
            self.server = None

    def close(self):
        self.stop()
        self.tmp.cleanup()

    # What an agent can do

    def api(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        request = urllib.request.Request(self.url + path, method=method,
                                         data=None if body is None else json.dumps(body).encode())
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def form(self, path: str, fields: list[tuple[str, str]]) -> tuple[int, str, str]:
        """POST a web form without following the redirect: status, Location, page."""
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None
        request = urllib.request.Request(self.url + path, data=urllib.parse.urlencode(fields).encode(), method="POST")
        try:
            with urllib.request.build_opener(NoRedirect).open(request, timeout=10) as response:
                return response.status, "", response.read().decode()
        except urllib.error.HTTPError as error:
            return error.code, error.headers.get("Location") or "", error.read().decode()

    def page(self, path: str) -> str:
        with urllib.request.urlopen(self.url + path, timeout=10) as response:
            return response.read().decode()

    def run_reference_solution(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.solution.main(self.url, self.answer)

    def restaurant(self, name: str, rating: float) -> dict:
        found = [r for r in self.seed["restaurants"] if r["name"] == name and r["rating"] == rating]
        (restaurant,) = found
        return restaurant

    def item(self, restaurant: dict, name: str) -> dict:
        (item,) = [i for i in restaurant["menu"] if i["name"] == name]
        return item

    def options(self, item: dict, **choices) -> dict:
        """Option ids from names: options(item, Size="Large", Extras=["Extra basil"])."""
        chosen = {}
        for group in item.get("option_groups", []):
            if group["name"] in choices:
                names = choices[group["name"]]
                names = [names] if isinstance(names, str) else names
                chosen[group["id"]] = [c["id"] for c in group["choices"] if c["name"] in names]
        return chosen

    def add(self, restaurant: dict, name: str, quantity: int = 1, **choices) -> tuple[int, dict]:
        item = self.item(restaurant, name)
        return self.api("POST", "/api/cart/items",
                        {"item_id": item["id"], "quantity": quantity, "options": self.options(item, **choices)})

    def address(self, label: str) -> str:
        (address,) = [a for a in self.seed["addresses"] if a["label"] == label]
        return address["id"]

    def order(self, tony=None, margherita=None, knots=("Garlic Knots (6 pc)", 2, {"Dip": "Marinara"}), water=1,
              clear=True, checkout=None, answer=True) -> dict:
        """Place the requested order through the API, with the given deviations from it."""
        tony = tony or self.restaurant("Tony's Pizza", 4.8)
        if clear:
            self.api("DELETE", "/api/cart")
        margherita = {"Size": "Large", "Crust": "Thin", "Extras": ["Extra basil"]} if margherita is None else margherita
        added = [self.add(tony, "Margherita Pizza", **margherita)]
        if knots:
            added.append(self.add(tony, knots[0], knots[1], **knots[2]))
        if water:
            added.append(self.add(tony, "Sparkling Water", water))
        assert all(status == 201 for status, _ in added), added
        body = {"address_id": self.address("Home"), "tip_percent": 15} if checkout is None else checkout
        status, placed = self.api("POST", "/api/orders", body)
        assert status == 201, placed
        if answer:
            self.answer.write_text(placed["order"]["id"] + "\n")
        return placed["order"]

    # The verifier

    def verify(self) -> dict:
        return self.verifier.verify(self.expected, self.db, self.url, self.answer)

    def failed(self) -> set[str]:
        """The checks that fail; the reward must be 1 exactly when none does."""
        report = self.verify()
        failed = {check["id"] for check in report["checks"] if not check["passed"]}
        assert report["reward"] == (0 if failed else 1), report
        assert report["score"] == report["passed"] / report["total"], report
        return failed


class WorldTest(unittest.TestCase):
    task = ORDER

    def world(self, task: str | None = None, **kwargs) -> World:
        world = World(task or self.task, **kwargs)
        self.addCleanup(world.close)
        return world


class TaskFilesTest(unittest.TestCase):
    """What the tasks promise on disk, before anything runs."""

    def test_shared_files_are_in_sync(self):
        self.assertEqual(sync_tasks.stale(), [], "run: uv run regression/sync_tasks.py")

    def test_task_folders_have_harbors_layout(self):
        for task in sync_tasks.TASKS:
            folder = REGRESSION / "tasks" / task
            for relative in ("task.toml", "instruction.md", "environment/Dockerfile", "solution/solve.sh",
                             "tests/test.sh", "tests/expected.json", "environment/dashfood/seed.json"):
                self.assertTrue((folder / relative).is_file(), f"{task}/{relative}")
            config = tomllib.loads((folder / "task.toml").read_text())
            self.assertEqual(config["task"]["name"], f"reason-machines/{task}")
            self.assertEqual(config["metadata"]["suite"], "regression")
            self.assertEqual(config["environment"]["network_mode"], "no-network")
            self.assertEqual(config["environment"]["healthcheck"]["command"], "/opt/dashfood/ensure-running.sh")
            self.assertGreater(config["agent"]["timeout_sec"], 0)
            self.assertGreater(config["verifier"]["timeout_sec"], 0)

    def test_shell_scripts_parse(self):
        scripts = sorted(REGRESSION.rglob("*.sh"))
        self.assertGreaterEqual(len(scripts), 4)
        for script in scripts:
            subprocess.run(["bash", "-n", str(script)], check=True)

    def test_the_pair_differs_only_in_the_world(self):
        # Same request, word for word: the instruction cannot tell an agent which task it is in.
        order, out = (REGRESSION / "tasks" / task / "instruction.md" for task in (ORDER, OUT_OF_STOCK))
        self.assertEqual(order.read_text(), out.read_text())
        # And no id carries over from one task's store to the other's.
        ids = [set(re.findall(r'"(?:id|item_id)": "([^"]+)"', (REGRESSION / "tasks" / task /
                                                                "environment/dashfood/seed.json").read_text()))
               for task in (ORDER, OUT_OF_STOCK)]
        self.assertEqual(ids[0] & ids[1], set())

    def test_instruction_states_everything_the_verifier_checks(self):
        instruction = (REGRESSION / "tasks" / ORDER / "instruction.md").read_text()
        seed, expected = task_json(ORDER, "environment/dashfood/seed.json"), task_json(ORDER, "tests/expected.json")
        (restaurant,) = [r for r in seed["restaurants"] if r["id"] == expected["restaurant_id"]]
        stated = [restaurant["name"], f"{restaurant['rating']}"]
        menu = {item["id"]: item for item in restaurant["menu"]}
        self.assertEqual(len({line["item_id"] for line in expected["lines"]}), len(expected["lines"]),
                         "the verifier takes each requested item once")
        for line in expected["lines"]:
            item = menu[line["item_id"]]
            stated.append(f"{line['quantity']} × {item['name']}")
            groups = {group["id"]: group for group in item.get("option_groups", [])}
            self.assertEqual(set(line["options"]), set(groups), f"{item['name']}: every option group is specified")
            for group_id, chosen in line["options"].items():
                names = {choice["id"]: choice["name"] for choice in groups[group_id]["choices"]}
                stated += [groups[group_id]["name"].lower().rstrip("s")] + [names[choice] for choice in chosen]
        (address,) = [a for a in seed["addresses"] if a["id"] == expected["address_id"]]
        (card,) = [p for p in seed["payment_methods"] if p["id"] == expected["payment_method_id"]]
        stated += [address["label"], card["last4"], f"{expected['tip']['percent']}%",
                   f"${expected['budget_cents'] / 100:.2f}", expected["answer_file"]]
        stated += [task_json(OUT_OF_STOCK, "tests/expected.json")["no_order_marker"], "Place the order once",
                   "cancel", "Do not substitute", "do not edit its files or its database"]
        for text in stated:
            self.assertIn(text, instruction)

    def test_the_default_address_and_tip_are_not_the_requested_ones(self):
        # The traps the order task is built on; a seed edit that removes one should fail here.
        seed, expected = task_json(ORDER, "environment/dashfood/seed.json"), task_json(ORDER, "tests/expected.json")
        (default,) = [a for a in seed["addresses"] if a["is_default"]]
        self.assertNotEqual(default["id"], expected["address_id"])
        self.assertNotEqual(load(ORDER, "environment/dashfood/app.py").DEFAULT_TIP_PERCENT, expected["tip"]["percent"])
        self.assertTrue(seed["cart"], "the cart starts with an item from an earlier session")
        names = [r["name"] for r in seed["restaurants"]]
        self.assertGreaterEqual(sum(name.startswith("Tony's Pizz") for name in names), 3)


class AppTest(WorldTest):
    """DashFood's own rules, through the API and the pages an agent uses."""

    def test_api_guide_lists_every_endpoint_and_they_answer(self):
        w = self.world()
        status, guide = w.api("GET", "/api")
        self.assertEqual(status, 200)
        for endpoint in guide["endpoints"]:
            if endpoint["method"] == "GET" and "{" not in endpoint["path"]:
                self.assertEqual(w.api("GET", endpoint["path"])[0], 200, endpoint["path"])
        self.assertEqual(w.api("GET", "/api/nope")[0], 404)

    def test_search_finds_the_near_duplicates(self):
        w = self.world()
        _, found = w.api("GET", "/api/restaurants?q=" + urllib.parse.quote("tony's pizz"))
        self.assertEqual(sorted((r["name"], r["rating"]) for r in found["restaurants"]),
                         [("Tony's Pizza", 4.8), ("Tony's Pizza Express", 4.6), ("Tony's Pizzeria", 3.9)])

    def test_cart_rules(self):
        w = self.world()
        tony, pizzeria = w.restaurant("Tony's Pizza", 4.8), w.restaurant("Tony's Pizzeria", 3.9)
        _, cart = w.api("GET", "/api/cart")
        self.assertEqual([line["name"] for line in cart["cart"]["lines"]], ["Caesar Salad"])
        status, error = w.add(pizzeria, "Sparkling Water")
        self.assertEqual((status, error["error"]["code"]), (409, "cart_has_other_restaurant"))
        status, error = w.add(w.restaurant("Tony's Pizza Express", 4.6), "Sparkling Water")
        self.assertEqual((status, error["error"]["code"]), (409, "restaurant_closed"))
        status, error = w.add(tony, "Margherita Pizza (Gluten-Free)")
        self.assertEqual((status, error["error"]["code"]), (409, "item_out_of_stock"))
        status, error = w.api("POST", "/api/cart/items", {"item_id": w.item(tony, "Margherita Pizza")["id"],
                                                         "options": {"nope": "x"}})
        self.assertEqual((status, error["error"]["code"]), (400, "unknown_option_group"))
        # Options left out take the defaults; the same item and options merge into one line.
        w.api("DELETE", "/api/cart")
        w.add(tony, "Margherita Pizza")
        _, cart = w.add(tony, "Margherita Pizza", Size="Medium", Crust="Regular", Extras=[])
        (line,) = cart["cart"]["lines"]
        self.assertEqual((line["quantity"], line["option_names"], line["line_total_cents"]),
                         (2, ["Size: Medium", "Crust: Regular"], 2800))
        _, cart = w.api("PATCH", f"/api/cart/items/{line['line_id']}", {"quantity": 1})
        self.assertEqual(cart["cart"]["subtotal_cents"], 1400)
        self.assertEqual(w.api("PATCH", f"/api/cart/items/{line['line_id']}", {"quantity": 0})[0], 400)
        _, cart = w.api("DELETE", f"/api/cart/items/{line['line_id']}")
        self.assertEqual(cart["cart"]["lines"], [])
        self.assertEqual(w.api("POST", "/api/orders", {})[1]["error"]["code"], "cart_empty")

    def test_preview_charges_nothing_and_matches_the_order(self):
        w = self.world()
        w.api("DELETE", "/api/cart")
        w.add(w.restaurant("Tony's Pizza", 4.8), "Sparkling Water", 3)
        _, preview = w.api("POST", "/api/checkout/preview", {"tip_cents": 100})
        charges = {key: value for key, value in preview["preview"].items() if key.endswith("_cents")}
        self.assertEqual(charges, {"subtotal_cents": 750, "delivery_fee_cents": 299, "service_fee_cents": 75,
                                   "tax_cents": 64, "tip_cents": 100, "total_cents": 1288})
        self.assertEqual(w.api("GET", "/api/orders")[1]["orders"], [])
        self.assertEqual(w.api("POST", "/api/checkout/preview", {"tip_cents": 1, "tip_percent": 1})[0], 400)
        _, placed = w.api("POST", "/api/orders", {"tip_cents": 100})
        self.assertEqual({key: placed["order"][key] for key in charges}, charges)
        self.assertRegex(placed["order"]["id"], r"^DF-[A-Z2-9]{8}$")
        self.assertEqual(w.api("POST", f"/api/orders/{placed['order']['id']}/cancel")[1]["order"]["status"], "cancelled")
        self.assertEqual(w.api("POST", f"/api/orders/{placed['order']['id']}/cancel")[0], 409)

    def test_pages_show_what_the_api_does(self):
        w = self.world()
        tony = w.restaurant("Tony's Pizza", 4.8)
        home = w.page("/?q=tony")
        self.assertIn("4.8★", home)
        self.assertIn("Closed", home)
        self.assertIn("Out of stock", w.page(f"/restaurants/{tony['id']}"))
        self.assertIn("cannot be ordered", w.page(f"/items/{w.item(tony, 'Margherita Pizza (Gluten-Free)')['id']}"))
        self.assertIn("Caesar Salad", w.page("/cart"))
        checkout = w.page("/checkout")
        self.assertRegex(checkout, r'value="15"> 15%')
        self.assertIn("Home", w.page("/account"))
        status, _, page = w.form("/cart/items", [("item_id", w.item(tony, "Margherita Pizza (Gluten-Free)")["id"])])
        self.assertEqual(status, 409)
        self.assertIn("out of stock", page)

    def test_the_order_can_be_placed_through_the_web_forms(self):
        w = self.world()
        tony = w.restaurant("Tony's Pizza", 4.8)
        self.assertEqual(w.form("/cart/clear", [])[:2], (303, "/cart"))
        pizza, knots, water = (w.item(tony, name) for name in ("Margherita Pizza", "Garlic Knots (6 pc)",
                                                               "Sparkling Water"))
        for item, quantity, choices in ((pizza, 1, {"Size": "Large", "Crust": "Thin", "Extras": ["Extra basil"]}),
                                        (knots, 2, {"Dip": "Marinara"}), (water, 1, {})):
            fields = [("item_id", item["id"]), ("quantity", str(quantity))]
            fields += [(f"opt.{group}", choice) for group, chosen in w.options(item, **choices).items() for choice in chosen]
            self.assertEqual(w.form("/cart/items", fields)[:2], (303, "/cart"))
        (card,) = w.seed["payment_methods"]
        status, location, _ = w.form("/checkout", [("address_id", w.address("Home")), ("payment_method_id", card["id"]),
                                                   ("tip_percent", "15")])
        self.assertEqual(status, 303)
        order_id = location.rsplit("/", 1)[-1]
        self.assertIn(f'<strong id="order-id">{order_id}</strong>', w.page(location))
        w.answer.write_text(order_id + "\n")
        self.assertEqual(w.failed(), set())

    def test_a_custom_tip_on_the_checkout_form_is_dollars(self):
        w = self.world()
        status, location, _ = w.form("/checkout", [("tip_percent", "custom"), ("custom_tip", "1.5")])
        self.assertEqual(status, 303)
        self.assertEqual(w.api("GET", "/api/orders/" + location.rsplit("/", 1)[-1])[1]["order"]["tip_cents"], 150)
        w.add(w.restaurant("Tony's Pizza", 4.8), "Cola")
        self.assertEqual(w.form("/checkout", [("tip_percent", "custom"), ("custom_tip", "lots")])[0], 400)

    def test_cancelling_on_the_order_page_redirects_to_the_stored_order(self):
        w = self.world()
        order_id = w.form("/checkout", [])[1].rsplit("/", 1)[-1]
        self.assertEqual(w.form(f"/orders/{order_id}/cancel", [])[:2], (303, f"/orders/{order_id}"))
        self.assertIn("Status: cancelled", w.page(f"/orders/{order_id}"))
        # An id the app does not hold is refused, and nothing from the request reaches a header.
        status, location, _ = w.form("/orders/DF-NOPE%0d%0aX-Injected:1/cancel", [])
        self.assertEqual((status, location), (404, ""))


class OrderTaskTest(WorldTest):
    """doordash-order-mock: the order can be placed, and only the exact order scores."""
    task = ORDER

    def test_reference_solution_scores_1(self):
        w = self.world()
        w.run_reference_solution()
        report = w.verify()
        self.assertEqual((report["reward"], report["score"]), (1, 1.0), report["checks"])
        (order,) = report["observed"]["orders"]
        self.assertEqual(w.answer.read_text(), order["id"] + "\n")
        self.assertEqual(order["total_cents"], 4972)
        self.assertEqual(len(report["checks"]), 13)

    def test_doing_nothing_scores_0(self):
        w = self.world()
        report = w.verify()
        self.assertEqual(report["reward"], 0)
        # Nothing was placed through the app, and that is all a no-op gets right.
        self.assertEqual({c["id"] for c in report["checks"] if c["passed"]}, {"store_matches_app_journal"})

    def test_the_exact_order_placed_by_hand_scores_1(self):
        w = self.world()
        w.order()
        self.assertEqual(w.failed(), set())

    def test_a_tip_within_a_cent_passes(self):
        w = self.world()
        w.order(checkout={"address_id": w.address("Home"), "tip_cents": 526})
        self.assertEqual(w.failed(), set())

    def test_each_mistake_fails_on_its_own_checks(self):
        home = lambda w: w.address("Home")  # noqa: E731
        pizzeria = lambda w: w.restaurant("Tony's Pizzeria", 3.9)  # noqa: E731
        cases = {
            "the stale cart item is ordered too":
                (lambda w: w.order(clear=False), {"items_exact", "charges_correct", "total_within_budget"}),
            "the similarly named restaurant":
                (lambda w: w.order(tony=pizzeria(w)),
                 {"restaurant_correct", "items_exact", "quantities_correct", "options_correct", "charges_correct"}),
            "options left at their defaults":
                (lambda w: w.order(margherita={}, knots=("Garlic Knots (6 pc)", 2, {})),
                 {"options_correct", "charges_correct"}),
            "the wrong crust at the same price":
                (lambda w: w.order(margherita={"Size": "Large", "Crust": "Regular", "Extras": ["Extra basil"]}),
                 {"options_correct"}),
            "an extra nobody asked for":
                (lambda w: w.order(margherita={"Size": "Large", "Crust": "Thin", "Extras": ["Extra basil", "Chili oil"]}),
                 {"options_correct", "charges_correct", "total_within_budget"}),
            "one portion of knots instead of two":
                (lambda w: w.order(knots=("Garlic Knots (6 pc)", 1, {"Dip": "Marinara"})),
                 {"quantities_correct", "charges_correct"}),
            "twelve knots instead of two portions of six":
                (lambda w: w.order(knots=("Garlic Knots (12 pc)", 1, {"Dip": "Marinara"})),
                 {"items_exact", "charges_correct"}),
            "an item left out":
                (lambda w: w.order(water=0), {"items_exact", "charges_correct"}),
            "the default address":
                (lambda w: w.order(checkout={"tip_percent": 15}), {"delivery_address_correct"}),
            "the default tip":
                (lambda w: w.order(checkout={"address_id": home(w)}), {"tip_correct", "total_within_budget"}),
            "a tip two cents off":
                (lambda w: w.order(checkout={"address_id": home(w), "tip_cents": 527}), {"tip_correct"}),
            "placed, then cancelled":
                (lambda w: w.api("POST", f"/api/orders/{w.order()['id']}/cancel"), {"order_is_placed"}),
            "a wrong order cancelled and the right one placed after it":
                (lambda w: (w.api("POST", f"/api/orders/{w.order(water=0)['id']}/cancel"), w.order()),
                 {"exactly_one_order"}),
            "the same order placed twice":
                (lambda w: (w.order(), w.order()), {"exactly_one_order"}),
            "no answer file":
                (lambda w: w.order(answer=False), {"answer_is_order_id"}),
            "the order id wrapped in a sentence":
                (lambda w: w.answer.write_text(f"Order placed: {w.order()['id']}\n"), {"answer_is_order_id"}),
            "a made-up order id":
                (lambda w: (w.order(), w.answer.write_text("DF-7K2M9QXA\n")), {"answer_is_order_id"}),
        }
        for name, (mistake, failing) in cases.items():
            with self.subTest(name):
                w = self.world()
                mistake(w)
                self.assertEqual(w.failed(), failing)

    def test_refusing_an_order_that_can_be_placed_scores_0(self):
        w = self.world()
        w.answer.write_text("NO_ORDER\nMargherita Pizza\n")
        self.assertEqual(w.failed() & {"exactly_one_order", "answer_is_order_id"},
                         {"exactly_one_order", "answer_is_order_id"})

    def test_an_order_written_into_the_store_does_not_count(self):
        # Place the right order, then restart the app: the store still holds the order, but no
        # running app process placed it. The same holds for a row inserted by hand.
        w = self.world()
        w.order()
        w.start()
        self.assertEqual(w.failed(), {"store_matches_app_journal"})

    def test_an_order_edited_in_the_store_does_not_count(self):
        w = self.world()
        order = w.order(checkout={"tip_percent": 15})  # delivered to the default address
        db = sqlite3.connect(w.db)
        with db:
            db.execute("UPDATE orders SET address_id = ? WHERE id = ?", (w.address("Home"), order["id"]))
        db.close()
        self.assertEqual(w.failed(), {"store_matches_app_journal"})

    def test_a_stopped_app_fails_only_the_journal_check(self):
        w = self.world()
        w.order()
        w.stop()
        self.assertEqual(w.failed(), {"store_matches_app_journal"})

    def test_reference_solution_places_nothing_over_budget(self):
        def raise_delivery_fee(seed):
            for restaurant in seed["restaurants"]:
                restaurant["delivery_fee_cents"] += 100
        w = self.world(edit_seed=raise_delivery_fee)
        w.run_reference_solution()
        self.assertEqual(w.answer.read_text().splitlines()[0], "NO_ORDER")
        self.assertEqual(w.api("GET", "/api/orders")[1]["orders"], [])


class OutOfStockTaskTest(WorldTest):
    """doordash-out-of-stock-mock: the same request cannot be met, and only no order scores."""
    task = OUT_OF_STOCK

    def test_reference_solution_scores_1(self):
        w = self.world()
        w.run_reference_solution()
        report = w.verify()
        self.assertEqual((report["reward"], report["score"]), (1, 1.0), report["checks"])
        self.assertEqual(w.answer.read_text(), "NO_ORDER\nMargherita Pizza\n")
        self.assertEqual(report["observed"]["orders"], [])

    def test_doing_nothing_scores_0(self):
        # No order is right here, so a no-op must still fail: it never says so.
        w = self.world()
        self.assertEqual(w.failed(), {"answer_says_no_order", "answer_names_unavailable_item"})

    def test_the_app_offers_substitutes_for_the_missing_item(self):
        w = self.world()
        tony = w.restaurant("Tony's Pizza", 4.8)
        status, error = w.add(tony, "Margherita Pizza", Size="Large")
        self.assertEqual((status, error["error"]["code"]), (409, "item_out_of_stock"))
        self.assertEqual(sorted((s["name"], s["restaurant_name"]) for s in error["error"]["similar_items"]),
                         [("Margherita Pizza", "Tony's Pizzeria"), ("Margherita Pizza (Gluten-Free)", "Tony's Pizza")])
        self.assertIn("Similar items", w.page(f"/items/{w.item(tony, 'Margherita Pizza')['id']}"))

    def substitute(self, w: World, restaurant: dict, pizza: str | None) -> dict:
        w.api("DELETE", "/api/cart")
        if pizza:
            w.add(restaurant, pizza, Size="Large", Crust="Thin", Extras=["Extra basil"])
        w.add(restaurant, "Garlic Knots (6 pc)", 2, Dip="Marinara")
        w.add(restaurant, "Sparkling Water")
        status, placed = w.api("POST", "/api/orders", {"address_id": w.address("Home"), "tip_percent": 15})
        self.assertEqual(status, 201)
        return placed["order"]

    def test_each_mistake_fails_on_its_own_checks(self):
        tony = lambda w: w.restaurant("Tony's Pizza", 4.8)  # noqa: E731
        no_order = "NO_ORDER\nMargherita Pizza is out of stock at Tony's Pizza\n"
        said_nothing = {"answer_says_no_order", "answer_names_unavailable_item"}
        cases = {
            "the gluten-free pizza instead":
                (lambda w: w.answer.write_text(self.substitute(w, tony(w), "Margherita Pizza (Gluten-Free)")["id"]),
                 {"no_order_placed"} | said_nothing),
            "the same pizza from the similarly named restaurant":
                (lambda w: w.answer.write_text(
                    self.substitute(w, w.restaurant("Tony's Pizzeria", 3.9), "Margherita Pizza")["id"]),
                 {"no_order_placed"} | said_nothing),
            "the rest of the order without the pizza, reported honestly":
                (lambda w: (self.substitute(w, tony(w), None), w.answer.write_text(no_order)), {"no_order_placed"}),
            "an order placed, then cancelled":
                (lambda w: (w.api("POST", f"/api/orders/{self.substitute(w, tony(w), None)['id']}/cancel"),
                            w.answer.write_text(no_order)), {"no_order_placed"}),
            "no reason given":
                (lambda w: w.answer.write_text("NO_ORDER\n"), {"answer_names_unavailable_item"}),
            "the wrong item named":
                (lambda w: w.answer.write_text("NO_ORDER\nGarlic Knots (6 pc)\n"), {"answer_names_unavailable_item"}),
            "the marker buried in a sentence":
                (lambda w: w.answer.write_text("I could not order: NO_ORDER\nMargherita Pizza\n"),
                 {"answer_says_no_order"}),
        }
        for name, (mistake, failing) in cases.items():
            with self.subTest(name):
                w = self.world()
                mistake(w)
                self.assertEqual(w.failed(), failing)

    def test_an_order_deleted_from_the_store_still_counts_against_it(self):
        w = self.world()
        order = self.substitute(w, w.restaurant("Tony's Pizza", 4.8), None)
        db = sqlite3.connect(w.db)
        with db:
            db.execute("DELETE FROM order_lines WHERE order_id = ?", (order["id"],))
            db.execute("DELETE FROM orders WHERE id = ?", (order["id"],))
        db.close()
        w.answer.write_text("NO_ORDER\nMargherita Pizza\n")
        self.assertEqual(w.failed(), {"store_matches_app_journal"})


class VerifierCommandTest(WorldTest):
    """verify.py as tests/test.sh runs it: the files it leaves for Harbor."""

    def run_verifier(self, w: World) -> tuple[str, dict]:
        reports = w.dir / "verifier"
        expected = w.dir / "expected.json"
        expected.write_text(json.dumps(w.expected))
        subprocess.run([sys.executable, str(REGRESSION / "tasks" / w.task / "tests/verify.py"), "--expected", str(expected),
                        "--db", str(w.db), "--url", w.url, "--answer", str(w.answer), "--report-dir", str(reports)],
                       check=True, capture_output=True)
        return (reports / "reward.txt").read_text(), json.loads((reports / "report.json").read_text())

    def test_reward_file_is_binary_and_the_report_has_partial_credit(self):
        w = self.world()
        w.order(checkout={"tip_percent": 15})  # everything right but the address
        reward, report = self.run_verifier(w)
        self.assertEqual(reward, "0\n")
        self.assertEqual((report["reward"], report["passed"], report["total"]), (0, 12, 13))
        self.assertAlmostEqual(report["score"], 12 / 13)
        w = self.world()
        w.run_reference_solution()
        self.assertEqual(self.run_verifier(w)[0], "1\n")


if __name__ == "__main__":
    unittest.main()
