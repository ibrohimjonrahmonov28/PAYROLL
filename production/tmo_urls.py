from django.urls import path

from production import tmo_views as views

app_name = 'tmo'

urlpatterns = [
    path('', views.tmo_dashboard, name='dashboard'),
    path('receive/', views.tmo_receive_hub_view, name='receive'),
    path('receive/manual/', views.tmo_receive_manual_post, name='receive_manual'),
    path('api/receive-context/', views.tmo_receive_context_api, name='receive_context_api'),
    path('orders/<int:order_id>/', views.tmo_order_detail, name='order_detail'),
    path('orders/<int:order_id>/receive/', views.tmo_receive_order_lot, name='receive_order_lot'),
    path('lots/', views.tmo_lots_list, name='lots_list'),
    path('lines/<int:line_id>/measure/', views.tmo_measure_line, name='measure_line'),
    path('lines/<int:line_id>/dispatch-cutting/', views.tmo_dispatch_cutting, name='dispatch_cutting'),
    path('lines/<int:line_id>/issue/', views.tmo_issue_line, name='issue_line'),
    path('lines/<int:line_id>/return-from-cutting/', views.tmo_direct_return, name='direct_return'),
    path('lines/<int:line_id>/to-leftover/', views.tmo_transfer_to_leftover, name='to_leftover'),
    path('dispatches/', views.tmo_dispatches_view, name='dispatches'),
    path('returns/<int:movement_id>/accept/', views.tmo_accept_return_view, name='accept_return'),
    path('returns/<int:movement_id>/reject/', views.tmo_reject_return_view, name='reject_return'),
    path('balances/', views.tmo_other_balances_view, name='other_balances'),
    path('balances/create/', views.tmo_create_balance_view, name='create_balance'),
    path('balances/<int:balance_id>/delete/', views.tmo_delete_balance_view, name='delete_balance'),
    path('balances/<int:balance_id>/receive/', views.tmo_receive_balance_lot, name='receive_balance_lot'),
    path('leftovers/', views.tmo_leftovers_view, name='leftovers'),
    path('leftovers/receive/', views.tmo_receive_leftover, name='receive_leftover'),
    path('samples/', views.tmo_samples_view, name='samples'),
    path('samples/receive/', views.tmo_receive_sample, name='receive_sample'),
    path('report/', views.tmo_source_report, name='source_report'),
]
