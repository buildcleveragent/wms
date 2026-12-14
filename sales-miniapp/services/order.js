import { api } from '../utils/request'

export const orderService = {
  preview: (payload) => api.previewSaleMiniOrder(payload),
  create: (payload, key) => api.createSaleMiniOrder(payload, key),
  list: (params) => api.saleMiniOrders(params),
  detail: (id, params, options) => api.saleMiniOrder(id, params, options),
  cancel: (id) => api.cancelSaleMiniOrder(id),
  afterSales: (params = {}) => api.saleMiniAfterSales(params),
  afterSale: (orderId, reason = '') =>
    api.createSaleMiniAfterSale({
      order_id: orderId,
      request_type: 'REFUND',
      reason,
    }),
}
