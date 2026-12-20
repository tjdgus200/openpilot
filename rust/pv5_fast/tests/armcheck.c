#include <stdint.h>
#include <assert.h>
#include <stdio.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>
typedef struct {void *p;size_t len;} Span;
extern int pv5_fast_abi(void);
extern int pv5_jl_image(void*,size_t,void*,size_t);
extern int pv5_jl_map(void*,size_t,size_t,void*,size_t,unsigned);
extern int pv5_jl_finite(void*,size_t,size_t);
extern int pv5_jl_chunks(Span*,size_t,size_t,uint16_t,uint32_t,uint32_t,void*,size_t);
extern int pv5_jl_prefetch(void*,size_t);
extern int pv5_jl_transfer(int,Span*,size_t,double,int);
extern int pv5_nav_limit_indices(size_t,size_t,size_t*,size_t);
extern long pv5_display_b64_encode(void*,size_t,void*,size_t);
extern int pv5_geometry_sample_path(size_t,float*,size_t,double*,double*);
extern int pv5_display_alpha_bounds(const uint8_t*,size_t,uint32_t,uint32_t,uint32_t*);
extern int pv5_display_recolor_rgba(uint8_t*,size_t,uint8_t,uint8_t,uint8_t);
extern long pv5_update_block(int,uint8_t,uint64_t,uint64_t,uint8_t*,size_t);
int main() {
 unsigned char px[]={1,2,3,0,255,255,255,10,50,40,30,8,0,0,0,0};
 uint32_t box[4]={0};
 assert(pv5_display_alpha_bounds(px,16,2,2,box)==1 && box[0]==1 && box[1]==0 && box[2]==1 && box[3]==0);
 assert(pv5_display_recolor_rgba(px,16,11,12,13)==1 && px[4]==11 && px[5]==12 && px[6]==13 && px[7]==10);
 assert(pv5_display_alpha_bounds(px,15,2,2,box)==-1);
 FILE *testfile=tmpfile();assert(testfile);assert(fwrite(px,1,16,testfile)==16);fflush(testfile);
 uint8_t framed[21]={0};assert(pv5_update_block(fileno(testfile),1,4,258,framed,21)==21);
 assert(framed[0]==1 && framed[1]==2 && framed[2]==1 && !memcmp(framed+9,px+4,12));fclose(testfile);
 static unsigned char pixels[65536], map[65536], wire[98304], reassembled[65536];
 static float fp[65536];
 static uint16_t half[65536];
 assert(pv5_fast_abi()==3);
 for(int i=0;i<65536;i++)pixels[i]=i;
 assert(pv5_jl_image(pixels,sizeof pixels,half,sizeof half)==1);
 for(int i=0;i<65536;i++) assert((float)((__fp16*)half)[i]==pixels[i]);
 assert(pv5_jl_map(pixels,65536,0,fp,sizeof fp,1)==1);
 assert(pv5_jl_finite(fp,sizeof fp,4)==1);
 assert(pv5_jl_map(fp,sizeof fp,0,map,65536,0)==1 && !memcmp(map,pixels,65536));
 Span parts[2]={{pixels,9},{pixels+9,65527}};
 assert(pv5_jl_chunks(parts,2,65536,8,42,123,wire,81920)==3);
 assert(pv5_jl_prefetch(wire+32,32736)==49152);
 for(int i=0;i<3;i++){int n=i==2?96:32720;
 memcpy(reassembled+i*32720,wire+32768*i+48,n);}
 assert(!memcmp(reassembled,pixels,65536));
 size_t idx[3];assert(pv5_nav_limit_indices(6,3,idx,3)==3 && idx[1]==2 && idx[2]==5);
 char dest[4];assert(pv5_display_b64_encode("PV5",3,dest,4)==4 && !memcmp(dest,"UFY1",4));
 float path[]={0,1,2,10,3,4};double d[]={0,5,10},out[9];
 assert(pv5_geometry_sample_path(2,path,3,d,out)==1 && out[4]==2 && out[5]==3);
 int sock[2];assert(!socketpair(AF_UNIX,SOCK_STREAM,0,sock));
 struct timespec now;clock_gettime(CLOCK_MONOTONIC,&now);
 Span rx={map,65536};memset(map,0,65536);
 assert(pv5_jl_transfer(sock[0],parts,2,now.tv_sec+3.,1)==1);
 assert(pv5_jl_transfer(sock[1],&rx,1,now.tv_sec+3.,0)==1 && !memcmp(map,pixels,65536));
 close(sock[0]);close(sock[1]);puts("ARM64 ABI, image, map, finite, chunks, prefetch, navigation, display, geometry, IPC passed");
}
