/* Host-only MLX-C ABI double. Handles have separate IDs and ownership;
 * no Metal framework, generator, model or MLX implementation is linked. */
#include "mlx/c/mlx.h"
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>
enum { EVAL=1, DRAIN=2, FREE=4, VOID_FREE=8, CONSTRUCT=16, GRID=32, SYNC=64,
       PEAK=128, STATUS_ONLY=256, MESSAGE_ONLY=512 };
static int flags,next_id,live,attempted[64],occupied[64],syncs,evals,after_submit,submitted,readbacks,doubles;
static mlx_error_handler_func handler;
static void *handler_data;
static void emit(const char *s){assert(handler);handler(s,handler_data);}
static void *create(void){assert(next_id < 62);int i=++next_id;occupied[i]=1;live++;return (void*)(uintptr_t)i;}
static int id(void*p){int i=(int)(uintptr_t)p;assert(i>=1 && i<=next_id && occupied[i]);return i;}
static int release(void *p,bool fail){if(!p)return 0;assert(!after_submit);int i=id(p);if(attempted[i]++){doubles++;return 999;}if(fail)return 1;occupied[i]=0;live--;return 0;}
void mock_init(int v){flags=v;}
void mock_stale_message(void){emit("mock unrelated prior error");}
int mock_live(void){return live;}
int mock_doubles(void){return doubles;}
int mock_syncs(void){return syncs;}
int mock_evals(void){return evals;}
int mock_submitted(void){return submitted;}
int mock_readbacks(void){return readbacks;}
void mlx_set_error_handler(mlx_error_handler_func h,void *d,void(*destroy)(void*)){handler=h;handler_data=d;}
mlx_device mlx_device_new_type(mlx_device_type t,int index){assert(t==MLX_GPU);return (mlx_device){create()};}
mlx_stream mlx_stream_new_device(mlx_device d){id(d.ctx);return (mlx_stream){create()};}
int mlx_stream_get_device(mlx_device*d,mlx_stream s){id(s.ctx);d->ctx=create();return 0;}
int mlx_device_get_type(mlx_device_type*t,mlx_device d){id(d.ctx);*t=MLX_GPU;return 0;}
int mlx_device_free(mlx_device d){return release(d.ctx,false);}
int mlx_stream_free(mlx_stream s){return release(s.ctx,false);}
int mlx_get_peak_memory(size_t*n){if(flags&PEAK){emit("mock peak query");return 31;}*n=17;return 0;}
int mlx_synchronize(mlx_stream s){id(s.ctx);syncs++;if((syncs==1 && (flags&(DRAIN|SYNC))) || (flags&1024) || ((flags&2048)&&syncs<=2)){emit("mock synchronization");return 23;}after_submit=0;return 0;}
mlx_array mlx_array_new_data(const void *data,const int *shape,int dims,mlx_dtype t){
 void *p=create();
 if((flags&CONSTRUCT)&&t==MLX_UINT32)emit("mock constructor returned owned handle and error");
 return (mlx_array){p};
}
mlx_vector_string mlx_vector_string_new_data(const char** v,size_t n){return (mlx_vector_string){create()};}
mlx_vector_array mlx_vector_array_new_data(const mlx_array *a,size_t n){for(size_t i=0;i<n;i++)id(a[i].ctx);return (mlx_vector_array){create()};}
mlx_vector_array mlx_vector_array_new(void){return (mlx_vector_array){create()};}
mlx_fast_metal_kernel_config mlx_fast_metal_kernel_config_new(void){return (mlx_fast_metal_kernel_config){create()};}
mlx_fast_metal_kernel mlx_fast_metal_kernel_new(const char*n,mlx_vector_string i,mlx_vector_string o,const char*b,const char*h,bool e,bool atomic){
 assert(strcmp(n,"studio017_affine4_dot")==0);return (mlx_fast_metal_kernel){create()};
}
int mlx_fast_metal_kernel_config_add_output_arg(mlx_fast_metal_kernel_config c,const int*s,size_t n,mlx_dtype t){assert(n==1&&*s==1&&t==MLX_BFLOAT16);return 0;}
int mlx_fast_metal_kernel_config_set_grid(mlx_fast_metal_kernel_config c,int x,int y,int z){
 if(flags&GRID){emit("mock grid rejection");return 13;}return 0;
}
int mlx_fast_metal_kernel_config_set_thread_group(mlx_fast_metal_kernel_config c,int x,int y,int z){return 0;}
int mlx_fast_metal_kernel_apply(mlx_vector_array*v,mlx_fast_metal_kernel k,mlx_vector_array in,mlx_fast_metal_kernel_config c,mlx_stream s){
 id(s.ctx);id(v->ctx);submitted++;after_submit=1;return 0;
}
size_t mlx_vector_array_size(mlx_vector_array v){id(v.ctx);return 1;}
int mlx_vector_array_get(mlx_array*out,mlx_vector_array v,size_t i){assert(!out->ctx);out->ctx=create();return 0;}
size_t mlx_array_size(mlx_array a){id(a.ctx);return 1;}
mlx_dtype mlx_array_dtype(mlx_array a){id(a.ctx);return MLX_BFLOAT16;}
int mlx_view(mlx_array*out,mlx_array in,mlx_dtype t,mlx_stream s){assert(!out->ctx);out->ctx=create();return 0;}
int mlx_array_eval(mlx_array a){id(a.ctx);evals++;
 if(flags&(EVAL|MESSAGE_ONLY)){emit("mock kernel compilation failure");return (flags&EVAL)?17:0;}
 if(flags&STATUS_ONLY)return 37;return 0;
}
const uint16_t* mlx_array_data_uint16(mlx_array a){static const uint16_t val=0x3f80;assert(!after_submit);readbacks++;return &val;}
int mlx_array_free(mlx_array a){assert(!after_submit);bool fail=(flags&FREE)!=0 && a.ctx==(void*)(uintptr_t)next_id;
 if(fail)emit("mock array free rejection");return release(a.ctx,fail);}
int mlx_vector_array_free(mlx_vector_array v){return release(v.ctx,false);}
int mlx_vector_string_free(mlx_vector_string v){return release(v.ctx,false);}
void mlx_fast_metal_kernel_free(mlx_fast_metal_kernel k){release(k.ctx,false);if(flags&VOID_FREE)emit("mock void release error");}
void mlx_fast_metal_kernel_config_free(mlx_fast_metal_kernel_config c){release(c.ctx,false);}
