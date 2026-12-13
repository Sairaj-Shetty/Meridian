# Meridian — dbt lineage

*Generated* from `dbt_project/target/manifest.json` · *run* `20261213T061227Z-f4832d`

Generated, never hand-drawn: if a model's `ref` changes, this graph changes.

```mermaid
flowchart LR
  subgraph bronze_sg[BRONZE]
    src_bronze_category_translation["bronze.category_translation"]
    src_bronze_customers["bronze.customers"]
    src_bronze_geolocation["bronze.geolocation"]
    src_bronze_order_items["bronze.order_items"]
    src_bronze_order_payments["bronze.order_payments"]
    src_bronze_order_reviews["bronze.order_reviews"]
    src_bronze_orders["bronze.orders"]
    src_bronze_products["bronze.products"]
    src_bronze_sellers["bronze.sellers"]
  end
  subgraph silver_sg[SILVER]
    int_geolocation_by_zip["int_geolocation_by_zip"]
    int_orders_enriched["int_orders_enriched"]
    int_reviews_deduplicated["int_reviews_deduplicated"]
    silver_customers["silver_customers"]
    silver_geography["silver_geography"]
    silver_order_items["silver_order_items"]
    silver_products["silver_products"]
    silver_sellers["silver_sellers"]
    stg_category_translation["stg_category_translation"]
    stg_customers["stg_customers"]
    stg_geolocation["stg_geolocation"]
    stg_order_items["stg_order_items"]
    stg_order_payments["stg_order_payments"]
    stg_order_reviews["stg_order_reviews"]
    stg_orders["stg_orders"]
    stg_products["stg_products"]
    stg_sellers["stg_sellers"]
  end
  subgraph gold_sg[GOLD]
    dim_customer["dim_customer"]
    dim_geography["dim_geography"]
    dim_order_status["dim_order_status"]
    dim_payment_type["dim_payment_type"]
    dim_product["dim_product"]
    dim_seller["dim_seller"]
    fact_order_items["fact_order_items"]
    fact_orders["fact_orders"]
  end
    src_bronze_category_translation --> stg_category_translation
    src_bronze_customers --> stg_customers
    src_bronze_geolocation --> stg_geolocation
    src_bronze_order_items --> stg_order_items
    src_bronze_order_payments --> stg_order_payments
    src_bronze_order_reviews --> stg_order_reviews
    src_bronze_orders --> stg_orders
    src_bronze_products --> stg_products
    src_bronze_sellers --> stg_sellers
    dim_geography --> dim_customer
    int_geolocation_by_zip --> silver_customers
    int_geolocation_by_zip --> silver_geography
    int_geolocation_by_zip --> silver_sellers
    int_orders_enriched --> dim_order_status
    int_orders_enriched --> dim_payment_type
    int_orders_enriched --> fact_orders
    int_reviews_deduplicated --> int_orders_enriched
    silver_customers --> dim_customer
    silver_customers --> silver_order_items
    silver_geography --> dim_geography
    silver_order_items --> fact_order_items
    silver_order_items --> fact_orders
    silver_products --> dim_product
    silver_products --> silver_order_items
    silver_sellers --> dim_seller
    silver_sellers --> silver_order_items
    stg_category_translation --> silver_products
    stg_customers --> int_orders_enriched
    stg_customers --> silver_customers
    stg_customers --> silver_geography
    stg_customers --> silver_order_items
    stg_geolocation --> int_geolocation_by_zip
    stg_order_items --> silver_order_items
    stg_order_items --> silver_products
    stg_order_items --> silver_sellers
    stg_order_payments --> int_orders_enriched
    stg_order_reviews --> int_reviews_deduplicated
    stg_orders --> int_orders_enriched
    stg_orders --> silver_customers
    stg_orders --> silver_order_items
    stg_products --> silver_products
    stg_sellers --> silver_geography
    stg_sellers --> silver_sellers
```
