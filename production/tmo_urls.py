from django.urls import path

from production import tmo_views as views

app_name = 'tmo'

urlpatterns = [
    path('', views.tmo_dashboard, name='dashboard'),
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
    path('leftovers/', views.tmo_leftovers_view, name='leftovers'),
    path('leftovers/receive/', views.tmo_receive_leftover, name='receive_leftover'),
    path('samples/', views.tmo_samples_view, name='samples'),
    path('samples/receive/', views.tmo_receive_sample, name='receive_sample'),
]
