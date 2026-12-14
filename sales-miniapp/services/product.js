import { api } from '../utils/request'

export const productService = {
  home: (params) => api.saleMiniHome(params),
  categories: (params) => api.saleMiniCategories(params),
  brands: (params) => api.saleMiniBrands(params),
  list: (params, options) => api.saleMiniProducts(params, options),
  detail: (id, params) => api.saleMiniProduct(id, params),
}
