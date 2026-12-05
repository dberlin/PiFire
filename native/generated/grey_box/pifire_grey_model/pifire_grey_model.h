/*
 * Copyright (c) The acados authors.
 *
 * This file is part of acados.
 *
 * Licensed under the 2-Clause BSD License.
 */

#ifndef pifire_grey_MODEL
#define pifire_grey_MODEL

#ifdef __cplusplus
extern "C" {
#endif




int pifire_grey_dyn_disc_phi_fun(const real_t** arg, real_t** res, int* iw, real_t* w, void *mem);
int pifire_grey_dyn_disc_phi_fun_work(int *, int *, int *, int *);
const int *pifire_grey_dyn_disc_phi_fun_sparsity_in(int);
const int *pifire_grey_dyn_disc_phi_fun_sparsity_out(int);
int pifire_grey_dyn_disc_phi_fun_n_in(void);
int pifire_grey_dyn_disc_phi_fun_n_out(void);

int pifire_grey_dyn_disc_phi_fun_jac(const real_t** arg, real_t** res, int* iw, real_t* w, void *mem);
int pifire_grey_dyn_disc_phi_fun_jac_work(int *, int *, int *, int *);
const int *pifire_grey_dyn_disc_phi_fun_jac_sparsity_in(int);
const int *pifire_grey_dyn_disc_phi_fun_jac_sparsity_out(int);
int pifire_grey_dyn_disc_phi_fun_jac_n_in(void);
int pifire_grey_dyn_disc_phi_fun_jac_n_out(void);












#ifdef __cplusplus
} /* extern "C" */
#endif

#endif  // pifire_grey_MODEL
