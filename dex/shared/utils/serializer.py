from web3.datastructures import AttributeDict
from web3 import Web3
from eth_account._utils.legacy_transactions import serializable_unsigned_transaction_from_dict, encode_transaction
from hexbytes.main import HexBytes


def default_serializer(tx):
    obj = tx
    if isinstance(obj,(AttributeDict)):
        return {k: default_serializer(v) for k, v in obj.items()}
    elif isinstance(obj, HexBytes):
        return obj.hex()  # Convert HexBytes to a hexadecimal string
    elif isinstance(obj, (list, tuple)):
        return [default_serializer(item) for item in obj]
    elif isinstance(obj, (int,str,float,bool)):
        return obj
    elif isinstance(obj, (type(None))):
        return None
    raise TypeError(f"Type {type(obj)} is not JSON serializable")

def txFilter(self, raw_transaction):
    transaction = {
        'nonce': raw_transaction['nonce'],
        'gas': raw_transaction['gas'],
        'maxFeePerGas': raw_transaction['maxFeePerGas'],
        'maxPriorityFeePerGas': raw_transaction['maxPriorityFeePerGas'],
        'type': 2,
        'to': raw_transaction['to'],
        'value': raw_transaction['value'],
        'data': raw_transaction['input'],  
        'chainId': raw_transaction['chainId'],
        'accessList': raw_transaction['accessList'],
        'v': raw_transaction['v'],
        'r': raw_transaction['r'],
        's': raw_transaction['s'],
    }
    return transaction

def main(transaction):
    vsr = (
        transaction['v'],
        transaction['r'],
        transaction['s'],
    )
    # Create an unsigned transaction
    unsigned = serializable_unsigned_transaction_from_dict(transaction)
    # Sign the transaction using (v, r, s)
    signed = encode_transaction(unsigned, vsr)
    # Serialize the signed transaction to a hex string
    serialized_tx = Web3.to_hex(signed)
    return serialized_tx

def serialize(tx):
    normal = default_serializer(tx)
    filtered = txFilter(normal)
    serialized = main(filtered)
    return serialized