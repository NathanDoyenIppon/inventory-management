import math
import threading
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from typing import List, Optional
from pydantic import BaseModel, Field
from mock_data import inventory_items, orders, demand_forecasts, backlog_items, spending_summary, monthly_spending, category_spending, recent_transactions, purchase_orders

app = FastAPI(title="Factory Inventory Management System")

# Quarter mapping for date filtering
QUARTER_MAP = {
    'Q1-2025': ['2025-01', '2025-02', '2025-03'],
    'Q2-2025': ['2025-04', '2025-05', '2025-06'],
    'Q3-2025': ['2025-07', '2025-08', '2025-09'],
    'Q4-2025': ['2025-10', '2025-11', '2025-12']
}

def filter_by_month(items: list, month: Optional[str]) -> list:
    """Filter items by month/quarter based on order_date field"""
    if not month or month == 'all':
        return items

    if month.startswith('Q'):
        # Handle quarters
        if month in QUARTER_MAP:
            months = QUARTER_MAP[month]
            return [item for item in items if any(m in item.get('order_date', '') for m in months)]
    else:
        # Direct month match
        return [item for item in items if month in item.get('order_date', '')]

    return items

def apply_filters(items: list, warehouse: Optional[str] = None, category: Optional[str] = None,
                 status: Optional[str] = None) -> list:
    """Apply common filters to a list of items"""
    filtered = items

    if warehouse and warehouse != 'all':
        filtered = [item for item in filtered if item.get('warehouse') == warehouse]

    if category and category != 'all':
        filtered = [item for item in filtered if item.get('category', '').lower() == category.lower()]

    if status and status != 'all':
        filtered = [item for item in filtered if item.get('status', '').lower() == status.lower()]

    return filtered

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Data models
class InventoryItem(BaseModel):
    id: str
    sku: str
    name: str
    category: str
    warehouse: str
    quantity_on_hand: int
    reorder_point: int
    unit_cost: float
    location: str
    last_updated: str

class Order(BaseModel):
    id: str
    order_number: str
    customer: str
    items: List[dict]
    status: str
    order_date: str
    expected_delivery: str
    total_value: float
    actual_delivery: Optional[str] = None
    warehouse: Optional[str] = None
    category: Optional[str] = None

class DemandForecast(BaseModel):
    id: str
    item_sku: str
    item_name: str
    current_demand: int
    forecasted_demand: int
    trend: str
    period: str
    # Restocking attributes (used by /api/restocking/*)
    current_stock: int      # units currently on hand
    unit_cost: float        # purchase cost per unit, USD
    lead_time_days: int     # supplier delivery lead time in days
    supplier: str

class BacklogItem(BaseModel):
    id: str
    order_id: str
    item_sku: str
    item_name: str
    quantity_needed: int
    quantity_available: int
    days_delayed: int
    priority: str
    has_purchase_order: Optional[bool] = False

class PurchaseOrder(BaseModel):
    id: str
    backlog_item_id: str
    supplier_name: str
    quantity: int
    unit_cost: float
    expected_delivery_date: str
    status: str
    created_date: str
    notes: Optional[str] = None

class CreatePurchaseOrderRequest(BaseModel):
    backlog_item_id: str
    supplier_name: str
    quantity: int
    unit_cost: float
    expected_delivery_date: str
    notes: Optional[str] = None

# Restocking models
class RestockingRecommendationItem(BaseModel):
    sku: str
    name: str
    trend: str
    supplier: str
    quantity: int           # units recommended within the budget
    shortfall: int          # units needed to fully cover forecasted demand
    unit_cost: float
    line_total: float
    lead_time_days: int
    partial: bool           # True when the budget only covers part of the shortfall

class RestockingRecommendation(BaseModel):
    budget: float
    total_cost: float
    remaining_budget: float
    max_budget: float       # cost of covering every shortfall, upper bound for the budget slider
    items: List[RestockingRecommendationItem]

class RestockingOrderItemRequest(BaseModel):
    sku: str
    quantity: int = Field(gt=0)

class CreateRestockingOrderRequest(BaseModel):
    budget: float = Field(ge=0)
    items: List[RestockingOrderItemRequest]

class RestockingOrderLine(BaseModel):
    sku: str
    name: str
    supplier: str
    quantity: int
    unit_cost: float
    line_total: float
    lead_time_days: int

class RestockingOrder(BaseModel):
    id: str
    created_at: str
    budget: float
    items: List[RestockingOrderLine]
    total_cost: float
    lead_time_days: int     # longest line lead time: the order is complete once its slowest line arrives
    expected_delivery: str
    status: str

# Submitted restocking orders. Append-only, never reassigned. Held in memory like all
# other data, so it is lost on restart.
restocking_orders: List[dict] = []
# Endpoints run in a threadpool: this lock makes validate + id + append atomic, so two
# simultaneous requests cannot both order the same shortfall or share an order id.
restocking_lock = threading.Lock()

TREND_PRIORITY = {"increasing": 0, "stable": 1, "decreasing": 2}

def get_open_shortfalls() -> list:
    """Return forecast items that still need restocking, most urgent first.

    shortfall = forecasted demand - stock on hand - units already on submitted restocking
    orders. Counting submitted orders prevents ordering the same need twice, because
    stock on hand is never updated by this demo.
    """
    ordered_qty: dict = {}
    for order in restocking_orders:
        for line in order["items"]:
            ordered_qty[line["sku"]] = ordered_qty.get(line["sku"], 0) + line["quantity"]

    candidates = []
    for forecast in demand_forecasts:
        shortfall = (forecast["forecasted_demand"]
                     - forecast["current_stock"]
                     - ordered_qty.get(forecast["item_sku"], 0))
        if shortfall > 0:
            candidates.append({**forecast, "shortfall": shortfall})

    def growth(f: dict) -> float:
        # Guard against a zero current demand
        return (f["forecasted_demand"] - f["current_demand"]) / max(f["current_demand"], 1)

    # Urgency: increasing demand first, then stable, then decreasing. Inside each trend the
    # strongest forecast growth comes first. SKU is the final key so the order is stable.
    candidates.sort(key=lambda f: (TREND_PRIORITY.get(f["trend"], 1), -growth(f), f["item_sku"]))
    return candidates

def build_recommendations(budget: float) -> dict:
    """Greedy fill of the budget in urgency order.

    A line is taken in full when it fits. Otherwise we buy as many units as the remaining
    budget affords (flagged partial) and keep going: cheaper items further down the list
    may still fit in what is left.
    """
    candidates = get_open_shortfalls()
    # Floor to whole cents: rounding up (10.006 -> 10.01) could recommend a total above the budget
    remaining = math.floor(budget * 100 + 1e-9) / 100
    items = []

    for f in candidates:
        unit_cost = f["unit_cost"]
        full_cost = round(f["shortfall"] * unit_cost, 2)
        if full_cost <= remaining:
            quantity = f["shortfall"]
        else:
            quantity = math.floor(remaining / unit_cost) if unit_cost > 0 else 0
        if quantity < 1:
            continue

        line_total = round(quantity * unit_cost, 2)
        remaining = round(remaining - line_total, 2)
        items.append({
            "sku": f["item_sku"],
            "name": f["item_name"],
            "trend": f["trend"],
            "supplier": f["supplier"],
            "quantity": quantity,
            "shortfall": f["shortfall"],
            "unit_cost": unit_cost,
            "line_total": line_total,
            "lead_time_days": f["lead_time_days"],
            "partial": quantity < f["shortfall"],
        })

    return {
        "budget": budget,
        "total_cost": round(sum(i["line_total"] for i in items), 2),
        "remaining_budget": remaining,
        "max_budget": round(sum(f["shortfall"] * f["unit_cost"] for f in candidates), 2),
        "items": items,
    }

# API endpoints
@app.get("/")
def root():
    return {"message": "Factory Inventory Management System API", "version": "1.0.0"}

@app.get("/api/inventory", response_model=List[InventoryItem])
def get_inventory(
    warehouse: Optional[str] = None,
    category: Optional[str] = None
):
    """Get all inventory items with optional filtering"""
    return apply_filters(inventory_items, warehouse, category)

@app.get("/api/inventory/{item_id}", response_model=InventoryItem)
def get_inventory_item(item_id: str):
    """Get a specific inventory item"""
    item = next((item for item in inventory_items if item["id"] == item_id), None)
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")
    return item

@app.get("/api/orders", response_model=List[Order])
def get_orders(
    warehouse: Optional[str] = None,
    category: Optional[str] = None,
    status: Optional[str] = None,
    month: Optional[str] = None
):
    """Get all orders with optional filtering"""
    filtered_orders = apply_filters(orders, warehouse, category, status)
    filtered_orders = filter_by_month(filtered_orders, month)
    return filtered_orders

@app.get("/api/orders/{order_id}", response_model=Order)
def get_order(order_id: str):
    """Get a specific order"""
    order = next((order for order in orders if order["id"] == order_id), None)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    return order

@app.get("/api/demand", response_model=List[DemandForecast])
def get_demand_forecasts():
    """Get demand forecasts"""
    return demand_forecasts

@app.get("/api/restocking/recommendations", response_model=RestockingRecommendation)
def get_restocking_recommendations(budget: float = Query(0, ge=0, allow_inf_nan=False)):
    """Recommend items to restock from the demand forecast for a given budget (USD)"""
    return build_recommendations(budget)

@app.post("/api/restocking/orders", response_model=RestockingOrder)
def create_restocking_order(request: CreateRestockingOrderRequest):
    """Submit a restocking order. Costs are recomputed server-side from forecast data."""
    with restocking_lock:
        return _create_restocking_order(request)

def _create_restocking_order(request: CreateRestockingOrderRequest) -> dict:
    """Validate and store an order. Callers must hold restocking_lock."""
    # Checked here rather than with allow_inf_nan=False: FastAPI would echo the Infinity value
    # in its 422 body and fail to serialize it. A stored infinite budget would also break
    # every later GET /api/restocking/orders.
    if not math.isfinite(request.budget):
        raise HTTPException(status_code=400, detail="Budget must be a finite number")
    if not request.items:
        raise HTTPException(status_code=400, detail="Order must contain at least one item")

    skus = [line.sku for line in request.items]
    if len(set(skus)) != len(skus):
        raise HTTPException(status_code=400, detail="Duplicate SKUs in order")

    forecasts_by_sku = {f["item_sku"]: f for f in demand_forecasts}
    open_shortfalls = {f["item_sku"]: f["shortfall"] for f in get_open_shortfalls()}

    lines = []
    for requested in request.items:
        forecast = forecasts_by_sku.get(requested.sku)
        if not forecast:
            raise HTTPException(status_code=400, detail=f"Unknown SKU {requested.sku}")
        shortfall = open_shortfalls.get(requested.sku, 0)
        if requested.quantity > shortfall:
            raise HTTPException(
                status_code=400,
                detail=f"Quantity for {requested.sku} exceeds the open shortfall ({shortfall})"
            )
        # The client-side price is never trusted: cost always comes from the forecast data
        lines.append({
            "sku": requested.sku,
            "name": forecast["item_name"],
            "supplier": forecast["supplier"],
            "quantity": requested.quantity,
            "unit_cost": forecast["unit_cost"],
            "line_total": round(requested.quantity * forecast["unit_cost"], 2),
            "lead_time_days": forecast["lead_time_days"],
        })

    total_cost = round(sum(line["line_total"] for line in lines), 2)
    if total_cost > request.budget:
        raise HTTPException(
            status_code=400,
            detail=f"Order total {total_cost} exceeds the budget {request.budget}"
        )

    # Timezone-aware (UTC): a naive timestamp would be read as browser-local time and could
    # shift the displayed day when server and browser timezones differ.
    now = datetime.now(timezone.utc).replace(microsecond=0)
    lead_time_days = max(line["lead_time_days"] for line in lines)
    order = {
        "id": f"RST-{now.year}-{len(restocking_orders) + 1:04d}",
        "created_at": now.isoformat(),
        "budget": request.budget,
        "items": lines,
        "total_cost": total_cost,
        "lead_time_days": lead_time_days,
        "expected_delivery": (now + timedelta(days=lead_time_days)).isoformat(),
        "status": "Submitted",
    }
    restocking_orders.append(order)
    return order

@app.get("/api/restocking/orders", response_model=List[RestockingOrder])
def get_restocking_orders():
    """Get submitted restocking orders, most recent first"""
    return list(reversed(restocking_orders))

@app.get("/api/backlog", response_model=List[BacklogItem])
def get_backlog():
    """Get backlog items with purchase order status"""
    # Add has_purchase_order flag to each backlog item
    result = []
    for item in backlog_items:
        item_dict = dict(item)
        # Check if this backlog item has a purchase order
        has_po = any(po["backlog_item_id"] == item["id"] for po in purchase_orders)
        item_dict["has_purchase_order"] = has_po
        result.append(item_dict)
    return result

@app.get("/api/dashboard/summary")
def get_dashboard_summary(
    warehouse: Optional[str] = None,
    category: Optional[str] = None,
    status: Optional[str] = None,
    month: Optional[str] = None
):
    """Get summary statistics for dashboard with optional filtering"""
    # Filter inventory
    filtered_inventory = apply_filters(inventory_items, warehouse, category)

    # Filter orders
    filtered_orders = apply_filters(orders, warehouse, category, status)
    filtered_orders = filter_by_month(filtered_orders, month)

    total_inventory_value = sum(item["quantity_on_hand"] * item["unit_cost"] for item in filtered_inventory)
    low_stock_items = len([item for item in filtered_inventory if item["quantity_on_hand"] <= item["reorder_point"]])
    pending_orders = len([order for order in filtered_orders if order["status"] in ["Processing", "Backordered"]])
    total_backlog_items = len(backlog_items)

    return {
        "total_inventory_value": round(total_inventory_value, 2),
        "low_stock_items": low_stock_items,
        "pending_orders": pending_orders,
        "total_backlog_items": total_backlog_items,
        "total_orders_value": sum(order["total_value"] for order in filtered_orders)
    }

@app.get("/api/spending/summary")
def get_spending_summary():
    """Get spending summary statistics"""
    return spending_summary

@app.get("/api/spending/monthly")
def get_monthly_spending():
    """Get monthly spending breakdown"""
    return monthly_spending

@app.get("/api/spending/categories")
def get_category_spending():
    """Get spending by category"""
    return category_spending

@app.get("/api/spending/transactions")
def get_recent_transactions():
    """Get recent transactions"""
    return recent_transactions

@app.get("/api/reports/quarterly")
def get_quarterly_reports():
    """Get quarterly performance reports"""
    # Calculate quarterly statistics from orders
    quarters = {}

    for order in orders:
        order_date = order.get('order_date', '')
        # Determine quarter
        if '2025-01' in order_date or '2025-02' in order_date or '2025-03' in order_date:
            quarter = 'Q1-2025'
        elif '2025-04' in order_date or '2025-05' in order_date or '2025-06' in order_date:
            quarter = 'Q2-2025'
        elif '2025-07' in order_date or '2025-08' in order_date or '2025-09' in order_date:
            quarter = 'Q3-2025'
        elif '2025-10' in order_date or '2025-11' in order_date or '2025-12' in order_date:
            quarter = 'Q4-2025'
        else:
            continue

        if quarter not in quarters:
            quarters[quarter] = {
                'quarter': quarter,
                'total_orders': 0,
                'total_revenue': 0,
                'delivered_orders': 0,
                'avg_order_value': 0
            }

        quarters[quarter]['total_orders'] += 1
        quarters[quarter]['total_revenue'] += order.get('total_value', 0)
        if order.get('status') == 'Delivered':
            quarters[quarter]['delivered_orders'] += 1

    # Calculate averages and fulfillment rate
    result = []
    for q, data in quarters.items():
        if data['total_orders'] > 0:
            data['avg_order_value'] = round(data['total_revenue'] / data['total_orders'], 2)
            data['fulfillment_rate'] = round((data['delivered_orders'] / data['total_orders']) * 100, 1)
        result.append(data)

    # Sort by quarter
    result.sort(key=lambda x: x['quarter'])
    return result

@app.get("/api/reports/monthly-trends")
def get_monthly_trends():
    """Get month-over-month trends"""
    months = {}

    for order in orders:
        order_date = order.get('order_date', '')
        if not order_date:
            continue

        # Extract month (format: YYYY-MM-DD)
        month = order_date[:7]  # Gets YYYY-MM

        if month not in months:
            months[month] = {
                'month': month,
                'order_count': 0,
                'revenue': 0,
                'delivered_count': 0
            }

        months[month]['order_count'] += 1
        months[month]['revenue'] += order.get('total_value', 0)
        if order.get('status') == 'Delivered':
            months[month]['delivered_count'] += 1

    # Convert to list and sort
    result = list(months.values())
    result.sort(key=lambda x: x['month'])
    return result

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8001)
