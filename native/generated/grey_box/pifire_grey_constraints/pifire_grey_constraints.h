/*
 * Copyright (c) The acados authors.
 *
 * This file is part of acados.
 *
 * Licensed under the 2-Clause BSD License.
 */

#ifndef pifire_grey_CONSTRAINTS
#define pifire_grey_CONSTRAINTS

#ifdef __cplusplus
extern "C" {
#endif









int pifire_grey_constr_h_fun_jac_uxt_zt(const real_t** arg, real_t** res, int* iw, real_t* w, void *mem);
int pifire_grey_constr_h_fun_jac_uxt_zt_work(int *, int *, int *, int *);
const int *pifire_grey_constr_h_fun_jac_uxt_zt_sparsity_in(int);
const int *pifire_grey_constr_h_fun_jac_uxt_zt_sparsity_out(int);
int pifire_grey_constr_h_fun_jac_uxt_zt_n_in(void);
int pifire_grey_constr_h_fun_jac_uxt_zt_n_out(void);

int pifire_grey_constr_h_fun(const real_t** arg, real_t** res, int* iw, real_t* w, void *mem);
int pifire_grey_constr_h_fun_work(int *, int *, int *, int *);
const int *pifire_grey_constr_h_fun_sparsity_in(int);
const int *pifire_grey_constr_h_fun_sparsity_out(int);
int pifire_grey_constr_h_fun_n_in(void);
int pifire_grey_constr_h_fun_n_out(void);











int pifire_grey_constr_h_0_fun_jac_uxt_zt(const real_t** arg, real_t** res, int* iw, real_t* w, void *mem);
int pifire_grey_constr_h_0_fun_jac_uxt_zt_work(int *, int *, int *, int *);
const int *pifire_grey_constr_h_0_fun_jac_uxt_zt_sparsity_in(int);
const int *pifire_grey_constr_h_0_fun_jac_uxt_zt_sparsity_out(int);
int pifire_grey_constr_h_0_fun_jac_uxt_zt_n_in(void);
int pifire_grey_constr_h_0_fun_jac_uxt_zt_n_out(void);

int pifire_grey_constr_h_0_fun(const real_t** arg, real_t** res, int* iw, real_t* w, void *mem);
int pifire_grey_constr_h_0_fun_work(int *, int *, int *, int *);
const int *pifire_grey_constr_h_0_fun_sparsity_in(int);
const int *pifire_grey_constr_h_0_fun_sparsity_out(int);
int pifire_grey_constr_h_0_fun_n_in(void);
int pifire_grey_constr_h_0_fun_n_out(void);














#ifdef __cplusplus
} /* extern "C" */
#endif

#endif  // pifire_grey_CONSTRAINTS
