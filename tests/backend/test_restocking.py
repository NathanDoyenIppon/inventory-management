"""
Tests for restocking API endpoints (recommendations and submitted orders).
"""
import pytest

from main import restocking_orders


@pytest.fixture(autouse=True)
def clear_restocking_orders():
    """The app and its in-memory data are shared between tests: start each test with no orders."""
    restocking_orders.clear()
    yield
    restocking_orders.clear()


def get_recommendation(client, budget):
    response = client.get(f"/api/restocking/recommendations?budget={budget}")
    assert response.status_code == 200
    return response.json()


class TestRestockingRecommendations:
    """Test suite for GET /api/restocking/recommendations."""

    def test_recommendation_structure(self, client):
        """Test the response contains the budget summary and line items."""
        data = get_recommendation(client, 5000)

        for field in ["budget", "total_cost", "remaining_budget", "max_budget", "items"]:
            assert field in data
        assert len(data["items"]) > 0

        for item in data["items"]:
            for field in ["sku", "name", "trend", "supplier", "quantity", "shortfall",
                          "unit_cost", "line_total", "lead_time_days", "partial"]:
                assert field in item
            assert isinstance(item["quantity"], int)
            assert item["quantity"] > 0
            assert item["lead_time_days"] > 0

    def test_zero_budget_recommends_nothing(self, client):
        """Test that a zero budget gives no lines but still exposes max_budget."""
        data = get_recommendation(client, 0)
        assert data["items"] == []
        assert data["total_cost"] == 0
        assert data["max_budget"] > 0

    def test_default_budget_is_zero(self, client):
        """Test that the budget parameter is optional."""
        response = client.get("/api/restocking/recommendations")
        assert response.status_code == 200
        assert response.json()["items"] == []

    def test_negative_budget_rejected(self, client):
        """Test that a negative budget is a validation error."""
        response = client.get("/api/restocking/recommendations?budget=-1")
        assert response.status_code == 422

    @pytest.mark.parametrize("budget", [100, 1000, 5000, 12000, 20000])
    def test_total_cost_never_exceeds_budget(self, client, budget):
        """Test that the recommended cost stays within the budget."""
        data = get_recommendation(client, budget)

        assert data["total_cost"] <= budget
        assert abs(data["total_cost"] + data["remaining_budget"] - budget) < 0.01
        for item in data["items"]:
            assert abs(item["line_total"] - item["quantity"] * item["unit_cost"]) < 0.01

    def test_budget_at_max_covers_every_shortfall(self, client):
        """Test that a budget equal to max_budget fully covers all shortfalls."""
        max_budget = get_recommendation(client, 0)["max_budget"]
        data = get_recommendation(client, max_budget)

        assert len(data["items"]) > 0
        for item in data["items"]:
            assert item["quantity"] == item["shortfall"]
            assert item["partial"] is False
        assert abs(data["total_cost"] - max_budget) < 0.01

    def test_items_sorted_by_urgency(self, client):
        """Test that increasing items come first, then stable, then decreasing."""
        data = get_recommendation(client, get_recommendation(client, 0)["max_budget"])

        rank = {"increasing": 0, "stable": 1, "decreasing": 2}
        ranks = [rank[item["trend"]] for item in data["items"]]
        assert ranks == sorted(ranks)
        assert data["items"][0]["trend"] == "increasing"

    def test_small_budget_gives_partial_line(self, client):
        """Test that a budget smaller than the first need buys a partial quantity."""
        data = get_recommendation(client, 100)

        assert len(data["items"]) > 0
        first = data["items"][0]
        assert first["partial"] is True
        assert first["quantity"] < first["shortfall"]

    def test_larger_budget_never_recommends_less(self, client):
        """Test that raising the budget does not lower the recommended spend."""
        small = get_recommendation(client, 3000)["total_cost"]
        large = get_recommendation(client, 9000)["total_cost"]
        assert large >= small

    def test_demand_endpoint_exposes_restocking_fields(self, client):
        """Test that /api/demand returns the new restocking attributes."""
        response = client.get("/api/demand")
        assert response.status_code == 200

        for forecast in response.json():
            assert isinstance(forecast["current_stock"], int)
            assert isinstance(forecast["unit_cost"], (int, float))
            assert isinstance(forecast["lead_time_days"], int)
            assert forecast["supplier"]


class TestRestockingOrders:
    """Test suite for POST and GET /api/restocking/orders."""

    def place_recommended_order(self, client, budget):
        recommendation = get_recommendation(client, budget)
        payload = {
            "budget": budget,
            "items": [{"sku": i["sku"], "quantity": i["quantity"]} for i in recommendation["items"]],
        }
        return recommendation, client.post("/api/restocking/orders", json=payload)

    def test_get_orders_empty(self, client):
        """Test that no orders are returned before any submission."""
        response = client.get("/api/restocking/orders")
        assert response.status_code == 200
        assert response.json() == []

    def test_place_order(self, client):
        """Test submitting the recommended items."""
        recommendation, response = self.place_recommended_order(client, 9000)
        assert response.status_code == 200

        order = response.json()
        assert order["id"].startswith("RST-")
        assert order["status"] == "Submitted"
        assert order["budget"] == 9000
        assert len(order["items"]) == len(recommendation["items"])
        assert abs(order["total_cost"] - recommendation["total_cost"]) < 0.01

    def test_order_lead_time_is_longest_line(self, client):
        """Test that the order lead time is the maximum of its lines."""
        _, response = self.place_recommended_order(client, 20000)
        order = response.json()

        assert len(order["items"]) > 1
        assert order["lead_time_days"] == max(l["lead_time_days"] for l in order["items"])

    def test_order_expected_delivery_matches_lead_time(self, client):
        """Test that expected delivery is created_at plus the lead time."""
        from datetime import datetime, timedelta

        _, response = self.place_recommended_order(client, 5000)
        order = response.json()

        created = datetime.fromisoformat(order["created_at"])
        assert created.tzinfo is not None  # timestamps carry an explicit UTC offset
        expected = datetime.fromisoformat(order["expected_delivery"])
        assert expected - created == timedelta(days=order["lead_time_days"])

    def test_submitted_order_listed_most_recent_first(self, client):
        """Test that submitted orders appear in the list, newest first."""
        self.place_recommended_order(client, 2000)
        self.place_recommended_order(client, 2000)

        data = client.get("/api/restocking/orders").json()
        assert len(data) == 2
        assert data[0]["id"] > data[1]["id"]

    def test_ordered_units_are_no_longer_recommended(self, client):
        """Test that ordering reduces the open shortfall and the slider maximum."""
        before = get_recommendation(client, 0)["max_budget"]
        self.place_recommended_order(client, 5000)
        after = get_recommendation(client, 0)["max_budget"]
        assert after < before

    def test_empty_order_rejected(self, client):
        """Test that an order without items is rejected."""
        response = client.post("/api/restocking/orders", json={"budget": 1000, "items": []})
        assert response.status_code == 400

    def test_unknown_sku_rejected(self, client):
        """Test that an unknown SKU is rejected."""
        response = client.post(
            "/api/restocking/orders",
            json={"budget": 1000, "items": [{"sku": "NOPE-999", "quantity": 1}]},
        )
        assert response.status_code == 400
        assert "unknown sku" in response.json()["detail"].lower()

    def test_zero_quantity_rejected(self, client):
        """Test that a quantity of zero fails validation."""
        response = client.post(
            "/api/restocking/orders",
            json={"budget": 1000, "items": [{"sku": "WDG-001", "quantity": 0}]},
        )
        assert response.status_code == 422

    def test_quantity_above_shortfall_rejected(self, client):
        """Test that ordering more than the open shortfall is rejected."""
        response = client.post(
            "/api/restocking/orders",
            json={"budget": 1000000, "items": [{"sku": "WDG-001", "quantity": 100000}]},
        )
        assert response.status_code == 400
        assert "shortfall" in response.json()["detail"].lower()

    def test_total_above_budget_rejected(self, client):
        """Test that an order costing more than its budget is rejected."""
        response = client.post(
            "/api/restocking/orders",
            json={"budget": 10, "items": [{"sku": "WDG-001", "quantity": 100}]},
        )
        assert response.status_code == 400
        assert "budget" in response.json()["detail"].lower()

    def test_duplicate_sku_rejected(self, client):
        """Test that the same SKU twice in one order is rejected."""
        response = client.post(
            "/api/restocking/orders",
            json={"budget": 10000, "items": [
                {"sku": "WDG-001", "quantity": 1},
                {"sku": "WDG-001", "quantity": 1},
            ]},
        )
        assert response.status_code == 400

    def test_rejected_order_is_not_stored(self, client):
        """Test that a failed submission leaves no order behind."""
        client.post("/api/restocking/orders", json={"budget": 1, "items": [{"sku": "WDG-001", "quantity": 100}]})
        assert client.get("/api/restocking/orders").json() == []


class TestRestockingEdgeCases:
    """Edge cases found during review: non-finite budgets, cents rounding, repeated orders."""

    def test_infinite_budget_rejected_on_recommendations(self, client):
        """Test that an infinite budget is a validation error, not a 500."""
        response = client.get("/api/restocking/recommendations?budget=inf")
        assert response.status_code == 422

    def test_nan_budget_rejected_on_recommendations(self, client):
        """Test that a NaN budget is a validation error."""
        response = client.get("/api/restocking/recommendations?budget=nan")
        assert response.status_code == 422

    def test_infinite_budget_rejected_on_order(self, client):
        """Test that an infinite budget cannot be stored on an order."""
        response = client.post(
            "/api/restocking/orders",
            content='{"budget": Infinity, "items": [{"sku": "WDG-001", "quantity": 1}]}',
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 400
        # Nothing stored, and the orders list must stay serializable
        assert client.get("/api/restocking/orders").json() == []

    @pytest.mark.parametrize("budget", [10.006, 14.504, 999.999, 5000.005])
    def test_fractional_budget_never_exceeded(self, client, budget):
        """Test that sub-cent budgets are floored, so total_cost never exceeds the budget."""
        data = get_recommendation(client, budget)
        assert data["total_cost"] <= budget
        assert data["remaining_budget"] >= 0

    def test_fractional_budget_order_accepted(self, client):
        """Test that the recommended list can be ordered with the raw fractional budget."""
        recommendation = get_recommendation(client, 5000.005)
        payload = {
            "budget": recommendation["budget"],
            "items": [{"sku": i["sku"], "quantity": i["quantity"]} for i in recommendation["items"]],
        }
        assert client.post("/api/restocking/orders", json=payload).status_code == 200

    def test_second_order_for_same_shortfall_rejected(self, client):
        """Test that a stale list (already ordered) is rejected instead of double-ordering."""
        recommendation = get_recommendation(client, 5000)
        payload = {
            "budget": 5000,
            "items": [{"sku": i["sku"], "quantity": i["quantity"]} for i in recommendation["items"]],
        }
        assert client.post("/api/restocking/orders", json=payload).status_code == 200

        second = client.post("/api/restocking/orders", json=payload)
        assert second.status_code == 400
        assert "shortfall" in second.json()["detail"].lower()
        assert len(client.get("/api/restocking/orders").json()) == 1

    def test_order_ids_are_unique(self, client):
        """Test that consecutive orders get distinct ids."""
        for _ in range(3):
            recommendation = get_recommendation(client, 1500)
            payload = {
                "budget": 1500,
                "items": [{"sku": i["sku"], "quantity": i["quantity"]} for i in recommendation["items"]],
            }
            assert client.post("/api/restocking/orders", json=payload).status_code == 200

        ids = [o["id"] for o in client.get("/api/restocking/orders").json()]
        assert len(ids) == len(set(ids)) == 3
