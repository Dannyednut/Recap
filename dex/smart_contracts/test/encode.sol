// SPDX-License-Identifier: MIT
pragma solidity ^0.8.0;

contract Test{

    function encodeValue() public pure returns (bytes memory){
        address a = 0xA43fe16908251ee70EF74718545e4FE6C5cCEc9f;
        address b= 0x99B42F2B49C395D2a77D973f6009aBb5d67dA343;
        bytes memory vals = abi.encode(uint8(1), a, b);
        return vals;
    }

    function decodeValue() public pure returns (uint8){
        (uint8 val1) = abi.decode(encodeValue() , (uint8));
        return (val1);
    }
}
