/* Task-owned bounded virtual-pointer transport. Protocol license in protocols/. */
#define _POSIX_C_SOURCE 200809L
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <time.h>
#include <wayland-client.h>
#include "protocols/wlr-virtual-pointer-client.h"
static struct zwlr_virtual_pointer_manager_v1 *manager;
static struct wl_seat *seat;
static void added(void *data, struct wl_registry *registry, uint32_t name,const char *interface,uint32_t version) {
    (void)data;
    if(!strcmp(interface,"zwlr_virtual_pointer_manager_v1"))manager=wl_registry_bind(registry,name,&zwlr_virtual_pointer_manager_v1_interface,version<2?version:2);
    else if(!strcmp(interface,"wl_seat") && !seat)seat=wl_registry_bind(registry,name,&wl_seat_interface,1);
}
static void removed(void *data,struct wl_registry *registry,uint32_t name){(void)data;(void)registry;(void)name;}
static uint32_t now(void){struct timespec t;clock_gettime(CLOCK_MONOTONIC,&t);return (uint32_t)(t.tv_sec*1000+t.tv_nsec/1000000);}
int main(void){
    setvbuf(stdout,NULL,_IONBF,0);
    struct wl_display *display=wl_display_connect(NULL);if(!display)return 2;
    struct wl_registry *registry=wl_display_get_registry(display);
    const struct wl_registry_listener listener={added,removed};wl_registry_add_listener(registry,&listener,NULL);
    if(wl_display_roundtrip(display)<0 || !manager || !seat){wl_display_disconnect(display);return 3;}
    struct zwlr_virtual_pointer_v1 *pointer=zwlr_virtual_pointer_manager_v1_create_virtual_pointer(manager,seat);
    if(wl_display_roundtrip(display)<0){wl_display_disconnect(display);return 4;}
    puts("ready");char line[128],op[16];unsigned a,b,c,d;int steps;uint32_t held=0;int result=0;
    while(fgets(line,sizeof(line),stdin)){
        if(sscanf(line,"%15s",op)!=1)break;
        if(!strcmp(op,"quit"))break;
        if(!strcmp(op,"motion") && sscanf(line,"%*s %u %u %u %u",&a,&b,&c,&d)==4 && c && d && a<c && b<d && c<=100000 && d<=100000){
            zwlr_virtual_pointer_v1_motion_absolute(pointer,now(),a,b,c,d);
        }else if(!strcmp(op,"button") && sscanf(line,"%*s %u %u",&a,&b)==2 && a>=272 && a<=274 && b<=1){
            if((b && held) || (!b && held!=a)){result=5;break;}
            zwlr_virtual_pointer_v1_button(pointer,now(),a,b);held=b?a:0;
        }else if(!strcmp(op,"axis") && sscanf(line,"%*s %u %d",&a,&steps)==2 && a<=1 && (steps==1 || steps==-1)){
            zwlr_virtual_pointer_v1_axis_source(pointer,WL_POINTER_AXIS_SOURCE_WHEEL);
            zwlr_virtual_pointer_v1_axis_discrete(pointer,now(),a,wl_fixed_from_int(steps*15),steps);
        }else{result=5;break;}
        zwlr_virtual_pointer_v1_frame(pointer);if(wl_display_roundtrip(display)<0){result=6;break;}puts("ok");
    }
    if(held){zwlr_virtual_pointer_v1_button(pointer,now(),held,0);zwlr_virtual_pointer_v1_frame(pointer);wl_display_roundtrip(display);}
    zwlr_virtual_pointer_v1_destroy(pointer);zwlr_virtual_pointer_manager_v1_destroy(manager);wl_seat_destroy(seat);wl_registry_destroy(registry);wl_display_flush(display);wl_display_disconnect(display);return result;
}
